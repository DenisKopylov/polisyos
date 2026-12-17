from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from polisyos.core.contracts.capability_resolution import RequirementToCapabilityQuery
from polisyos.core.contracts.control import FetchPlan
from polisyos.data_requirement import (
    CapabilityBindingSnapshot,
    CapabilityRequirementResolution,
    DataRequirementCompiler,
    DataRequirementSpec,
)
from polisyos.fabric import SourceContract, project_data_requirement_to_catalog_needs
from polisyos.fabric.catalog.data_requirement_adapter import (
    build_source_contract_requirement_bindings,
    validate_catalog_candidate_fetch_plans,
)


def test_selected_source_contract_without_matching_requirement_is_rejected() -> None:
    report = build_source_contract_requirement_bindings(
        data_requirement_specs=[
            _spec(
                requirement_id="data-requirement:claim-msme",
                claim_id="claim-msme",
                families=("production_msme_panel",),
            )
        ],
        source_contract_candidates=[
            {
                "candidate_ref": "production_data:curated:datasets:generic",
                "source_family": "datasets",
                "present_facets": [
                    "source_contract_ref",
                    "dictionary_ref",
                    "schema_ref",
                    "field_refs",
                    "unit_refs",
                    "geography_refs",
                    "time_coverage_refs",
                    "freshness_ref",
                    "lineage_refs",
                    "transformation_refs",
                    "quality_assertion_refs",
                    "missingness_refs",
                    "claim_bindability_refs",
                ],
                "source_contract_validation": {"status": "pass"},
            }
        ],
        selected_candidate_refs=("production_data:curated:datasets:generic",),
    )

    rejected = [
        binding
        for binding in report["source_contract_bindings"]
        if binding["binding_status"] == "rejected"
    ]
    blocked = [
        binding
        for binding in report["source_contract_bindings"]
        if binding["binding_status"] == "blocked"
    ]

    assert report["schema_version"] == "policyos.fabric.data_requirement_bindings.v1"
    assert rejected[0]["candidate_ref"] == "production_data:curated:datasets:generic"
    assert rejected[0]["reason_code"] == "no_matching_data_requirement_spec"
    assert rejected[0]["authority_surface"] == "context_inventory"
    assert blocked[0]["requirement_id"] == "data-requirement:claim-msme"
    assert blocked[0]["reason_code"] == "required_source_family_absent"


def test_unselected_extra_source_contract_is_context_only_and_matching_contract_selected() -> None:
    report = build_source_contract_requirement_bindings(
        data_requirement_specs=[
            _spec(
                requirement_id="data-requirement:claim-credit",
                claim_id="claim-credit",
                families=("credit_program_registry",),
            ).model_copy(
                update={
                    "metadata": {
                        "source_contract_purpose": "policy_analysis",
                        "source_contract_decision_time": "2026-06-01T00:00:00Z",
                    }
                }
            )
        ],
        source_contract_candidates=[
            {
                "candidate_ref": "production_data:curated:credit:contract.credit",
                "source_family": "credit_program_registry",
                "present_facets": list(
                    _spec("r", "c", ("credit_program_registry",)).mandatory_facets
                ),
                "source_contract_validation": _verified_source_contract_validation(),
            },
            {
                "candidate_ref": "production_data:curated:datasets:generic",
                "source_family": "datasets",
                "present_facets": ["source_contract_ref"],
                "source_contract_validation": {"status": "pass"},
            },
        ],
    )

    statuses = {
        binding["candidate_ref"]: binding["binding_status"]
        for binding in report["source_contract_bindings"]
        if binding.get("candidate_ref")
    }
    assert statuses["production_data:curated:credit:contract.credit"] == "selected"
    assert statuses["production_data:curated:datasets:generic"] == "context_only"
    assert report["summary"] == {
        "requirements": 1,
        "selected": 1,
        "rejected": 0,
        "blocked": 0,
        "context_only": 1,
    }


@pytest.mark.parametrize(
    ("purpose", "decision_time", "disallowed_uses", "sunset_at", "expected_reason"),
    [
        (None, "2026-06-01T00:00:00Z", (), None, "source_contract_purpose_missing"),
        (
            "decision_support",
            "2026-06-01T00:00:00Z",
            (),
            None,
            "source_contract_purpose_not_allowed",
        ),
        ("policy_analysis", None, (), None, "source_contract_decision_time_missing"),
        (
            "policy_analysis",
            "2026-06-01T00:00:00",
            (),
            None,
            "source_contract_decision_time_not_aware",
        ),
        (
            "policy_analysis",
            "2026-06-01T00:00:00Z",
            ("policy_analysis",),
            None,
            "source_contract_purpose_disallowed",
        ),
        (
            "policy_analysis",
            "2030-01-01T00:00:00Z",
            (),
            "2030-01-01T00:00:00Z",
            "source_contract_sunset",
        ),
        (
            "policy_analysis",
            "2029-01-01T00:00:00Z",
            (),
            "2030-01-01T00:00:00Z",
            "source_contract_deprecation_effective",
        ),
    ],
)
def test_fabric_binding_rejects_missing_or_inapplicable_source_scope(
    purpose: object,
    decision_time: str | None,
    disallowed_uses: tuple[str, ...],
    sunset_at: str | None,
    expected_reason: str,
) -> None:
    spec = _spec(
        requirement_id="data-requirement:claim-credit",
        claim_id="claim-credit",
        families=("credit_program_registry",),
    ).model_copy(
        update={
            "metadata": {
                "source_contract_purpose": purpose,
                "source_contract_decision_time": decision_time,
            }
        }
    )
    report = build_source_contract_requirement_bindings(
        data_requirement_specs=[spec],
        source_contract_candidates=[
            {
                "candidate_ref": "production_data:curated:credit:contract.credit",
                "source_family": "credit_program_registry",
                "present_facets": list(spec.mandatory_facets),
                "source_contract_validation": _verified_source_contract_validation(
                    disallowed_uses=disallowed_uses,
                    sunset_at=sunset_at,
                ),
            }
        ],
    )
    binding = report["source_contract_bindings"][0]
    validation = binding["source_contract_validation"]

    assert binding["binding_status"] == "rejected"
    assert binding["reason_code"] == expected_reason
    assert validation["status"] == "pass"
    assert validation["scope_applicability"]["status"] == "blocked"
    assert expected_reason in validation["scope_applicability"]["reason_codes"]
    assert report["summary"]["selected"] == 0


@pytest.mark.parametrize("tamper", ["allowed_uses", "sunset_at"])
def test_fabric_binding_rejects_terms_projection_changed_after_content_verification(
    tamper: str,
) -> None:
    purpose = "decision_support" if tamper == "allowed_uses" else "policy_analysis"
    decision_time = "2026-06-01T00:00:00Z" if tamper == "allowed_uses" else "2030-01-01T00:00:00Z"
    spec = _spec(
        requirement_id="data-requirement:credit:tampered-terms",
        claim_id="claim-credit-tampered-terms",
        families=("credit_program_registry",),
    ).model_copy(
        update={
            "metadata": {
                "source_contract_purpose": purpose,
                "source_contract_decision_time": decision_time,
            }
        }
    )
    validation = _verified_source_contract_validation(
        sunset_at="2029-01-01T00:00:00Z" if tamper == "sunset_at" else None
    )
    evidence = validation["source_contract_evidence"][0]
    if tamper == "allowed_uses":
        evidence["terms"]["allowed_uses"] = ["decision_support", "policy_analysis", "reporting"]
    else:
        evidence["deprecation"]["sunset_at"] = "2035-01-01T00:00:00Z"
    original_hash = validation["content_hash"]

    report = build_source_contract_requirement_bindings(
        data_requirement_specs=[spec],
        source_contract_candidates=[
            {
                "candidate_ref": "production_data:curated:credit:contract.credit",
                "source_family": "credit_program_registry",
                "present_facets": list(spec.mandatory_facets),
                "source_contract_validation": validation,
            }
        ],
    )
    binding = report["source_contract_bindings"][0]

    assert validation["content_hash"] == original_hash
    assert validation["computed_content_hash"] == original_hash
    assert validation["content_hash_status"] == "verified"
    assert validation["status"] == "pass"
    assert binding["binding_status"] == "rejected"
    assert binding["reason_code"] == "source_contract_validation_not_verified"
    assert report["summary"]["selected"] == 0


@pytest.mark.parametrize("scope", ["missing_purpose", "missing_contract"])
def test_capability_selection_cannot_replace_source_contract_scope_proof(scope: str) -> None:
    metadata = {"source_contract_decision_time": "2026-06-01T00:00:00Z"}
    validation = _verified_source_contract_validation()
    if scope == "missing_purpose":
        source_validation = validation
    else:
        metadata["source_contract_purpose"] = "policy_analysis"
        source_validation = None
    spec = _spec(
        requirement_id="data-requirement:capability:unbound",
        claim_id="claim-capability-unbound",
        families=("credit_program_registry",),
    ).model_copy(update={"metadata": metadata})
    capability = {
        "requirement_id": spec.requirement_id,
        "status": "selected_proxy_with_limitation",
        "selected_capability_ref": "capability:credit-proxy",
    }
    if source_validation is not None:
        capability["source_contract_validation"] = source_validation
    report = build_source_contract_requirement_bindings(
        data_requirement_specs=[spec],
        source_contract_candidates=[],
        capability_bindings=[capability],
    )
    binding = report["source_contract_bindings"][0]

    assert binding["capability_binding_status"] == "selected_proxy_with_limitation"
    assert binding["binding_status"] == "blocked"
    assert binding["source_contract_validation"]["scope_applicability"]["status"] == "blocked"
    assert report["summary"]["selected"] == 0


def test_capability_binding_without_ref_blocks_source_family_fallback() -> None:
    spec = _spec(
        requirement_id="data-requirement:credit:capability-ref-missing",
        claim_id="claim-credit-capability-ref-missing",
        families=("credit_program_registry",),
    ).model_copy(
        update={
            "metadata": {
                "source_contract_purpose": "policy_analysis",
                "source_contract_decision_time": "2026-06-01T00:00:00Z",
            }
        }
    )
    report = build_source_contract_requirement_bindings(
        data_requirement_specs=[spec],
        source_contract_candidates=[
            {
                "candidate_ref": "production_data:curated:credit:contract.credit",
                "source_family": "credit_program_registry",
                "present_facets": list(spec.mandatory_facets),
                "source_contract_validation": _verified_source_contract_validation(),
            }
        ],
        capability_bindings=[
            {
                "requirement_id": spec.requirement_id,
                "status": "selected_proxy_with_limitation",
                "source_contract_validation": _verified_source_contract_validation(),
            }
        ],
    )
    binding = report["source_contract_bindings"][0]

    assert binding["candidate_ref"] is None
    assert binding["capability_binding_status"] == "selected_proxy_with_limitation"
    assert binding["binding_status"] == "blocked"
    assert binding["reason_code"] == "capability_binding_reference_missing"
    assert report["summary"]["selected"] == 0
    assert report["summary"]["blocked"] == 1


def test_fabric_binding_requires_verified_contract_evidence_before_scope_check() -> None:
    spec = _spec(
        requirement_id="data-requirement:claim-credit",
        claim_id="claim-credit",
        families=("credit_program_registry",),
    ).model_copy(
        update={
            "metadata": {
                "source_contract_purpose": "policy_analysis",
                "source_contract_decision_time": "2026-06-01T00:00:00Z",
            }
        }
    )
    report = build_source_contract_requirement_bindings(
        data_requirement_specs=[spec],
        source_contract_candidates=[
            {
                "candidate_ref": "production_data:curated:credit:contract.credit",
                "source_family": "credit_program_registry",
                "present_facets": list(spec.mandatory_facets),
                "source_contract_validation": {"status": "pass"},
            }
        ],
    )
    binding = report["source_contract_bindings"][0]

    assert binding["binding_status"] == "rejected"
    assert binding["reason_code"] == "source_contract_validation_not_verified"
    assert report["summary"]["selected"] == 0


def _verified_source_contract_validation(
    *,
    disallowed_uses: tuple[str, ...] = (),
    sunset_at: str | None = None,
) -> dict[str, object]:
    root = Path(__file__).resolve().parents[4]
    snapshot = json.loads(
        (root / "schemas/snapshots/fabric/source_contracts_v2.json").read_text(encoding="utf-8")
    )
    contract_payload = deepcopy(snapshot["contracts"]["ckan.catalog.generic"]["contract"])
    if disallowed_uses:
        contract_payload["terms"]["disallowed_uses"] = list(disallowed_uses)
    if sunset_at:
        contract_payload["deprecation"] = {
            "deprecated_at": "2029-01-01T00:00:00Z",
            "sunset_at": sunset_at,
            "replacement_contract_id": None,
            "reason": "The source contract is being retired for this test.",
            "migration_note": "Keep historical reads bound to the prior version.",
        }
    contract = SourceContract.model_validate(contract_payload)
    deprecated_at = contract.deprecation.deprecated_at if contract.deprecation else None
    actual_sunset_at = contract.deprecation.sunset_at if contract.deprecation else None
    content_hash = contract.content_hash
    return {
        "status": "pass",
        "source_contract_id": contract.id,
        "source_contract_ref": contract.id,
        "source_contract_version": contract.version,
        "source_contract_status": contract.status,
        "content_hash": content_hash,
        "computed_content_hash": content_hash,
        "content_hash_status": "verified",
        "_verified_source_contract_model": contract,
        "source_contract_evidence": [
            {
                "source_contract_id": contract.id,
                "version": contract.version,
                "status": contract.status,
                "content_hash": content_hash,
                "computed_content_hash": content_hash,
                "content_hash_status": "verified",
                "schema_status": "valid",
                "terms": {
                    "allowed_uses": sorted(set(contract.terms.allowed_uses)),
                    "disallowed_uses": sorted(set(contract.terms.disallowed_uses)),
                    "terms_url": contract.terms.terms_url,
                    "attribution_required": contract.terms.attribution_required,
                },
                "deprecation": {
                    "deprecated_at": (
                        deprecated_at.isoformat().replace("+00:00", "Z")
                        if deprecated_at is not None
                        else None
                    ),
                    "sunset_at": (
                        actual_sunset_at.isoformat().replace("+00:00", "Z")
                        if actual_sunset_at is not None
                        else None
                    ),
                    "replacement_contract_id": (
                        contract.deprecation.replacement_contract_id
                        if contract.deprecation
                        else None
                    ),
                },
                "provenance": ["bundle"],
                "issues": [],
            }
        ],
    }


@pytest.mark.parametrize("projected_ref", [None, "wrong.source", "ckan.catalog.generic"])
def test_capability_selection_does_not_authorize_unrelated_source_assets(
    projected_ref: str | None,
) -> None:
    report = build_source_contract_requirement_bindings(
        data_requirement_specs=[
            _spec(
                requirement_id="data-requirement:claim-msme",
                claim_id="claim-msme",
                families=("production_msme_panel",),
            ).model_copy(
                update={
                    "metadata": {
                        "source_contract_purpose": "policy_analysis",
                        "source_contract_decision_time": "2026-06-01T00:00:00Z",
                    }
                }
            )
        ],
        source_contract_candidates=[],
        capability_bindings=[
            {
                "requirement_id": "data-requirement:claim-msme",
                "status": "selected_proxy_with_limitation",
                "selected_capability_ref": "capability:firm_survival_signal__ua__wartime_2022",
                "construct_ref": "construct:firm_survival",
                "capability_index_ref": "capability-index:phase5",
                "construct_registry_ref": "construct-registry:v1",
                "authority_composition_rule_ref": "capability-authority-v1.0",
                "source_contract_validation": _verified_source_contract_validation(),
                # Even an equal self-asserted reference does not bind these files.
                "source_contract_ref": projected_ref,
                "source_assets": [
                    {
                        "ref": "parquet:dps_financials/firm_fundamentals_annual",
                        "fields": ["revenue", "assets", "employees"],
                    },
                    {
                        "ref": "parquet:distress_events/distress_events_panel_monthly",
                        "fields": ["event_flag", "event_count"],
                    },
                    {
                        "ref": "parquet:dps_tax_risk/compliance_distress_signals_monthly",
                        "fields": ["tax_debt", "risk_score"],
                    },
                ],
                "rights_envelope": {
                    "access_class": "government_administrative",
                    "public_export_allowed": "aggregate_only",
                },
                "quality_score": {"composite": 0.78},
                "limitations": ["Derived survival event; excludes informal firms."],
                "rejected_alternatives": [
                    {
                        "capability_ref": "capability:firm_survival_signal__ua__prewar",
                        "rejection_reason": "time_window_outside_claim",
                        "rejection_severity": "hard",
                    }
                ],
            }
        ],
    )

    assert report["summary"]["selected"] == 0
    assert report["summary"]["blocked"] == 1
    proposal = next(
        (row for row in report["source_contract_bindings"] if row["binding_status"] == "blocked"),
        None,
    )
    rejected = next(
        (row for row in report["source_contract_bindings"] if row["binding_status"] == "rejected"),
        None,
    )
    assert proposal is not None
    assert proposal["reason_code"] == "capability_source_contract_link_not_verified"
    assert proposal["capability_binding_status"] == "selected_proxy_with_limitation"
    assert proposal["source_contract_link_status"] == "verification_missing"
    assert rejected is not None, "expected a rejected source-contract binding"

    assert proposal["capability_ref"] == "capability:firm_survival_signal__ua__wartime_2022"
    assert proposal["construct_ref"] == "construct:firm_survival"
    assert proposal["capability_index_ref"] == "capability-index:phase5"
    assert proposal["construct_registry_ref"] == "construct-registry:v1"
    assert proposal["authority_composition_rule_ref"] == "capability-authority-v1.0"
    assert proposal["source_asset_refs"] == [
        "parquet:dps_financials/firm_fundamentals_annual",
        "parquet:distress_events/distress_events_panel_monthly",
        "parquet:dps_tax_risk/compliance_distress_signals_monthly",
    ]
    assert proposal["field_refs"] == [
        "assets",
        "employees",
        "event_count",
        "event_flag",
        "revenue",
        "risk_score",
        "tax_debt",
    ]
    assert proposal["rights_envelope"]["public_export_allowed"] == "aggregate_only"
    assert proposal["source_contract_validation"]["scope_applicability"]["status"] == "pass"
    assert proposal["quality_score"]["composite"] == 0.78
    assert rejected["capability_ref"] == "capability:firm_survival_signal__ua__prewar"
    assert rejected["reason_code"] == "time_window_outside_claim"
    assert report["summary"]["capability_binding_count"] == 2


def test_catalog_projection_refusal_preserves_unprofiled_typed_scope() -> None:
    spec = _spec(
        requirement_id="data-requirement:ua-health",
        claim_id="claim:ua-health",
        families=("health_panel",),
    ).model_dump(mode="json")

    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=spec)

    assert needs == ()
    assert report["disposition"] == "refused"
    assert report["reason_codes"] == ["scope_profile_not_established"]
    assert report["source_scope"] == {
        **spec["scope"],
        "quality_minima": spec["quality_minima"],
        "required_data_families": spec["required_data_families"],
        "recency_horizon": spec["recency_horizon"],
    }


def test_catalog_projection_preserves_same_family_jurisdiction_and_interval() -> None:
    projected = []
    for profile_id, geography, start, end in (
        ("ua-2026", "UA", "2026-01-01", "2026-12-31"),
        ("pl-2027", "PL", "2027-01-01", "2027-12-31"),
    ):
        spec = _profiled_spec(
            profile_id=profile_id,
            geography=geography,
            start=start,
            end=end,
        )
        resolution = _not_established_resolution(
            profile_id=profile_id,
            geography=geography,
            start=start,
            end=end,
            source_family=spec.required_data_families[0],
        )
        payload = spec.model_dump(mode="json")
        payload["capability_requirement_resolutions"] = [resolution.model_dump(mode="json")]
        needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=payload)

        assert report["disposition"] == "candidate_only"
        assert report["authority_status"] == "not_established"
        assert report["capability_resolution_status"] == "not_established"
        assert report["budget_status"] == "not_established_at_catalog_boundary"
        assert report["availability_status"] == "not_established_at_catalog_boundary"
        assert needs[0].metric == "health_panel"
        assert needs[0].geography == geography
        assert needs[0].time_start == start
        assert needs[0].time_end == end
        assert needs[0].granularity == "annual"
        assert needs[0].quality_min == spec.quality_minima.min_quality_score
        assert "compiled_requirement_fields_not_enforced_by_catalog_query" in report["limitations"]
        projected.append(needs[0].model_dump(mode="json"))

    assert projected[0] != projected[1]
    assert projected[0]["metric"] == projected[1]["metric"]


def test_catalog_projection_refuses_unrepresentable_budget_and_availability() -> None:
    spec = _profiled_spec(
        profile_id="ua-budgeted",
        geography="UA",
        start="2026-01-01",
        end="2026-12-31",
    ).model_dump(mode="json")
    spec["catalog_request_context"] = {
        "budget_fields": {"cost_budget_usd": 0},
        "availability_fields": {},
    }
    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=spec)
    assert needs == ()
    assert report["disposition"] == "refused"
    assert report["reason_codes"] == ["catalog_zero_budget_unrepresentable"]

    spec["catalog_request_context"] = {
        "budget_fields": {},
        "availability_fields": {"availability_filters": []},
    }
    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=spec)
    assert needs == ()
    assert report["disposition"] == "refused"
    assert report["reason_codes"] == ["catalog_availability_filter_unrepresentable"]


def test_catalog_projection_refuses_unrepresentable_time_role() -> None:
    payload = _profiled_spec(
        profile_id="ua-valid-time",
        geography="UA",
        start="2026-01-01",
        end="2026-12-31",
    ).model_dump(mode="json")
    payload["scope"]["time_role"] = "valid_time"
    payload["metadata"]["scope_profile"]["time_role"] = "valid_time"

    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=payload)

    assert needs == ()
    assert report["disposition"] == "refused"
    assert report["reason_codes"] == ["catalog_time_role_unrepresentable"]


def test_candidate_occurrence_projection_replays_compiler_scope_and_withholds_unit_basis() -> None:
    """Use the compiler owner digest and refuse removed or altered occurrence data."""

    scenario = {
        "scenario_id": "candidate-occurrence-adapter",
        "domain": "fiscal",
        "text": "Measure economic.gdp for the national economy.",
        "expected_evidence_contract": {"admissible_data_source_families": ["economic.gdp"]},
        "scenario_profile": {
            "profile_id": "candidate_acquisition_intent_case_ua_gdp",
            "jurisdiction": "UA",
            "population": "national economy",
            "time_window": {"start": "2024", "end": "2026"},
            "time_role": "observation_time",
            "granularity": "annual",
            "required_constructs": ["economic.gdp"],
            "candidate_construct_proposals": [],
            "candidate_occurrence": {
                "schema_version": "policyos.data_requirement.candidate_scope_occurrence.v1",
                "need_id": "ua_gdp",
                "measurement_unit": "percent",
                "period_basis": "calendar_year",
            },
        },
    }
    compiled = DataRequirementCompiler().compile_for_scenario(scenario)
    matches = tuple(
        spec for spec in compiled.specs if spec.required_data_families == ("economic.gdp",)
    )
    assert len(matches) == 1
    spec = matches[0]
    occurrence = spec.metadata["scope_profile"]["candidate_occurrence"]

    needs, report = project_data_requirement_to_catalog_needs(
        compiled_requirement_spec=spec.model_dump(mode="json")
    )
    assert len(needs) == 1
    assert report["source_scope"]["candidate_occurrence"] == occurrence
    assert "candidate_measurement_unit_not_enforced_by_catalog_query" in report["limitations"]
    assert "candidate_period_basis_not_enforced_by_catalog_query" in report["limitations"]
    assert "compiled_requirement_fields_not_enforced_by_catalog_query" in report["limitations"]

    removed = spec.model_dump(mode="json")
    removed["metadata"]["scope_profile"].pop("candidate_occurrence")
    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=removed)
    assert needs == ()
    assert report["reason_codes"] == ["candidate_scope_occurrence_missing"]

    changed_marker = spec.model_dump(mode="json")
    changed_marker["metadata"]["scope_profile"]["candidate_occurrence"]["measurement_unit"] = "usd"
    needs, report = project_data_requirement_to_catalog_needs(
        compiled_requirement_spec=changed_marker
    )
    assert needs == ()
    assert report["reason_codes"] == ["candidate_scope_occurrence_invalid"]
    assert "candidate_occurrence_scope_digest_mismatch" in report["detail"]

    changed = spec.model_dump(mode="json")
    changed["metadata"]["scope_profile"]["jurisdiction"] = "CA"
    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=changed)
    assert needs == ()
    assert report["reason_codes"] == ["candidate_scope_occurrence_invalid"]
    assert "candidate_occurrence_scope_digest_mismatch" in report["detail"]


def test_catalog_projection_refuses_interval_without_an_explicit_time_role() -> None:
    payload = _profiled_spec(
        profile_id="ua-unknown-time-role",
        geography="UA",
        start="2026-01-01",
        end="2026-12-31",
    ).model_dump(mode="json")
    payload["metadata"]["scope_profile"].pop("time_role")

    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=payload)

    assert needs == ()
    assert report["disposition"] == "refused"
    assert report["reason_codes"] == ["catalog_time_role_not_established"]


def test_catalog_projection_keeps_unbounded_time_role_unknown_as_candidate() -> None:
    payload = _profiled_spec(
        profile_id="ua-unbounded-time",
        geography="UA",
        start="2026-01-01",
        end="2026-12-31",
    ).model_dump(mode="json")
    payload["metadata"]["scope_profile"].pop("time_role")
    payload["metadata"]["scope_profile"]["time_window"] = {
        "start": None,
        "end": None,
    }

    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=payload)

    assert report["disposition"] == "candidate_only"
    assert report["authority_status"] == "not_established"
    assert report["source_scope"]["time_role"] is None
    assert needs[0].time_start is None
    assert needs[0].time_end is None
    assert "time_role_not_established" in report["limitations"]


def test_catalog_projection_refuses_resolution_geography_and_interval_mismatch() -> None:
    base = _profiled_spec(
        profile_id="ua-2026",
        geography="UA",
        start="2026-01-01",
        end="2026-12-31",
    ).model_dump(mode="json")
    for geography, start, expected_code in (
        ("PL", "2026-01-01", "capability_resolution_geography_mismatch"),
        ("UA", "2027-01-01", "capability_resolution_time_window_mismatch"),
    ):
        payload = dict(base)
        payload["capability_requirement_resolutions"] = [
            _not_established_resolution(
                profile_id="ua-2026",
                geography=geography,
                start=start,
                end="2026-12-31",
                source_family="health_panel",
            ).model_dump(mode="json")
        ]

        needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=payload)

        assert needs == ()
        assert report["disposition"] == "refused"
        assert report["reason_codes"] == [expected_code]


def test_catalog_projection_refuses_resolution_for_an_unrequested_construct() -> None:
    payload = _profiled_spec(
        profile_id="ua-2026",
        geography="UA",
        start="2026-01-01",
        end="2026-12-31",
    ).model_dump(mode="json")
    payload["metadata"]["scope_profile"]["required_constructs"] = ["correct_construct"]
    payload["capability_requirement_resolutions"] = [
        _not_established_resolution(
            profile_id="ua-2026",
            geography="UA",
            start="2026-01-01",
            end="2026-12-31",
            source_family="health_panel",
        ).model_dump(mode="json")
    ]

    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=payload)

    assert needs == ()
    assert report["disposition"] == "refused"
    assert report["reason_codes"] == ["capability_resolution_construct_mismatch"]


def test_catalog_projection_does_not_let_resolution_supply_missing_geography() -> None:
    payload = _profiled_spec(
        profile_id="profile:unlocated",
        geography="state_or_region",
        start="2026-01-01",
        end="2026-12-31",
    ).model_dump(mode="json")
    payload["scope"]["jurisdiction"] = None
    payload["metadata"]["scope_profile"]["jurisdiction"] = None
    payload["metadata"]["scope_profile"]["time_window"] = {
        "start": None,
        "end": None,
    }
    payload["capability_requirement_resolutions"] = [
        CapabilityRequirementResolution.model_validate(
            {
                "scope_profile_id": "profile:unlocated",
                "query": {
                    "requirement_id": "data-requirement:profile:unlocated:firm_survival",
                    "construct": "firm_survival",
                    "entity_scope": "firm",
                    "population_filter": {"type": "msmes"},
                    "geography": "UA",
                    "time_window": {"start": None, "end": None},
                    "claim_use": "claim_evidence_closeout",
                    "source_family_alias": "health_panel",
                },
                "state": "not_established",
                "binding": None,
                "reason_codes": ["capability_resolver_not_established"],
            }
        ).model_dump(mode="json")
    ]

    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=payload)

    assert needs == ()
    assert report["disposition"] == "refused"
    assert report["reason_codes"] == ["capability_resolution_geography_not_bound_to_requirement"]


def test_catalog_projection_carries_unestablished_geography_without_defaulting() -> None:
    payload = _profiled_spec(
        profile_id="profile:unlocated",
        geography="state_or_region",
        start="2026-01-01",
        end="2026-12-31",
    ).model_dump(mode="json")
    payload["scope"]["jurisdiction"] = None
    payload["metadata"]["scope_profile"]["jurisdiction"] = None
    payload["metadata"]["scope_profile"]["time_window"] = {"start": None, "end": None}

    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=payload)

    assert report["disposition"] == "candidate_only"
    assert report["source_scope"]["geography"] == "state_or_region"
    assert report["source_scope"]["catalog_geography"] is None
    assert needs[0].geography is None
    assert "geography_not_established" in report["limitations"]


def test_catalog_projection_derives_time_role_domain_from_requirement_schema() -> None:
    payload = _profiled_spec(
        profile_id="ua-unknown-time-role",
        geography="UA",
        start="2026-01-01",
        end="2026-12-31",
    ).model_dump(mode="json")
    payload["metadata"]["scope_profile"]["time_role"] = "unrecognized_time"

    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=payload)

    assert needs == ()
    assert report["disposition"] == "refused"
    assert report["reason_codes"] == ["scope_profile_time_role_invalid"]


def test_catalog_projection_refuses_missing_granularity_and_profile_mismatch() -> None:
    base = _profiled_spec(
        profile_id="ua-2026",
        geography="UA",
        start="2026-01-01",
        end="2026-12-31",
    ).model_dump(mode="json")
    base["metadata"]["scope_profile"].pop("granularity")
    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=base)
    assert needs == ()
    assert report["reason_codes"] == ["catalog_granularity_not_established"]

    base = _profiled_spec(
        profile_id="ua-2026",
        geography="UA",
        start="2026-01-01",
        end="2026-12-31",
    ).model_dump(mode="json")
    base["metadata"]["scope_profile"]["unrepresented_fields"] = ["scope.availability"]
    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=base)
    assert needs == ()
    assert report["reason_codes"] == ["scope_profile_fields_unrepresented"]

    base = _profiled_spec(
        profile_id="ua-2026",
        geography="UA",
        start="2026-01-01",
        end="2026-12-31",
    ).model_dump(mode="json")
    base["capability_requirement_resolutions"] = [
        _not_established_resolution(
            profile_id="pl-2027",
            geography="PL",
            start="2027-01-01",
            end="2027-12-31",
            source_family="health_panel",
        ).model_dump(mode="json")
    ]
    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=base)
    assert needs == ()
    assert report["reason_codes"] == ["capability_resolution_profile_mismatch"]


@pytest.mark.parametrize(
    ("construct", "family", "indicator", "population"),
    [
        (
            "economic.gdp",
            "wdi_nominal_gdp_annual",
            "NY.GDP.MKTP.CD",
            "national_economy",
        ),
        (
            "labor.unemployment_rate",
            "wdi_unemployment_laborforce_annual",
            "SL.UEM.TOTL.ZS",
            "total_labor_force",
        ),
    ],
)
def test_governed_candidate_descriptor_selects_actual_catalog_metric_without_claim_authority(
    construct: str, family: str, indicator: str, population: str
) -> None:
    """Use the real governed resolver result, not an always-success discovery stub."""

    payload = _source_candidate_spec(construct=construct, family=family, population=population)
    resolution = payload["capability_requirement_resolutions"][0]
    authority_before = resolution["binding"]

    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=payload)

    expected_catalog_metric = "gdp" if construct == "economic.gdp" else construct
    assert [need.metric for need in needs] == [expected_catalog_metric]
    assert needs[0].geography == "USA"
    assert needs[0].time_start == "2024-01-01"
    assert needs[0].time_end == "2024-12-31"
    assert report["schema_version"] == "policyos.fabric.catalog_data_need_projection.v2"
    assert report["authority_status"] == "not_established"
    assert report["candidate_discovery_satisfies_claim_evidence"] is False
    assert report["candidate_discovery_requires_native_source_admission"] is True
    constraint = report["candidate_source_constraints"][0]
    assert constraint["catalog_fetch_binding"]["dataset_id"] == indicator
    assert constraint["required_construct"] == construct
    assert constraint["declared_scope"]["population"] == population
    assert constraint["content_digest"].startswith("sha256:")
    assert constraint["query"] == resolution["query"]
    assert payload["capability_requirement_resolutions"][0]["binding"] == authority_before
    assert authority_before["status"].startswith("blocked_")
    plan = FetchPlan(plan_id="candidate-only", **constraint["catalog_fetch_binding"])
    validate_catalog_candidate_fetch_plans(requirement_projection=report, fetch_plans=[plan])


@pytest.mark.parametrize(
    ("field", "replacement", "reason"),
    [
        ("dataset_id", "OTHER.INDICATOR", "fetch_binding_mismatch"),
        ("connector_id", "files.tabular", "fetch_binding_mismatch"),
        ("profile_id", "other-profile", "fetch_binding_mismatch"),
        ("metric_id", "economic.gdp", "plan_metric_mismatch"),
    ],
)
def test_candidate_source_plan_identity_mismatch_is_not_a_selected_source(
    field: str, replacement: str, reason: str
) -> None:
    payload = _source_candidate_spec()
    _, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=payload)
    binding = report["candidate_source_constraints"][0]["catalog_fetch_binding"]
    wrong_plan = FetchPlan(plan_id="wrong-source", **{**binding, field: replacement})
    with pytest.raises(ValueError, match=f"catalog_candidate_source_{reason}"):
        validate_catalog_candidate_fetch_plans(
            requirement_projection=report, fetch_plans=[wrong_plan]
        )


def test_candidate_source_contract_also_constrains_fallback_and_missing_execution_binding() -> None:
    from polisyos.core.contracts.control import FetchPlanFallback

    payload = _source_candidate_spec()
    _, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=payload)
    binding = report["candidate_source_constraints"][0]["catalog_fetch_binding"]
    plan = FetchPlan(
        plan_id="bound-primary",
        **binding,
        fallbacks=[FetchPlanFallback(**{**binding, "dataset_id": "unrelated"})],
    )
    with pytest.raises(ValueError, match="catalog_candidate_source_fetch_binding_mismatch"):
        validate_catalog_candidate_fetch_plans(
            requirement_projection=report, fetch_plans=[plan], allow_fallback=True
        )
    report["candidate_source_constraints"][0]["catalog_fetch_binding"] = None
    with pytest.raises(ValueError, match="catalog_candidate_source_fetch_binding_mismatch"):
        validate_catalog_candidate_fetch_plans(
            requirement_projection=report,
            fetch_plans=[plan.model_copy(update={"fallbacks": []})],
        )


@pytest.mark.parametrize("field", ["population", "entity_scope"])
def test_candidate_descriptor_cannot_change_the_compiled_population_or_entity(field: str) -> None:
    payload = _source_candidate_spec()
    payload["metadata"]["scope_profile"][field] = "unrelated"
    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=payload)
    assert needs == ()
    assert report["disposition"] == "refused"
    assert report["reason_codes"] == [
        "scope_profile_population_conflict"
        if field == "population"
        else "capability_resolution_entity_scope_mismatch"
    ]


@pytest.mark.parametrize("family", ["wdi_nominal_gdp_annual", "economic.gdp"])
def test_metadata_only_discovery_keeps_legacy_family_search_explicitly_unbound(family: str) -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    resolver = RequirementToCapabilityResolver.governed_fixture(Path(__file__).resolve().parents[4])
    source = next(
        capability
        for capability in resolver.capabilities
        if capability.construct_id == "economic.gdp"
    )
    metadata_only = source.model_copy(
        update={
            "source_assets": tuple(
                asset.model_copy(update={"metadata": {}}) for asset in source.source_assets
            )
        }
    )
    payload = _source_candidate_spec(
        family=family, resolver=RequirementToCapabilityResolver(capabilities=(metadata_only,))
    )
    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=payload)
    assert [need.metric for need in needs] == [family]
    assert "candidate_catalog_fetch_binding_not_established" in report["limitations"]
    assert (
        report["candidate_source_constraints"][0]["catalog_fetch_binding_status"]
        == "not_established"
    )
    assert report["authority_status"] == "not_established"
    assert report["candidate_discovery_satisfies_claim_evidence"] is False
    validate_catalog_candidate_fetch_plans(
        requirement_projection=report,
        fetch_plans=[
            FetchPlan(
                plan_id="legacy-family",
                metric_id=family,
                connector_id="files.tabular",
                dataset_id="legacy-recorded-file",
            )
        ],
    )


@pytest.mark.parametrize("corruption", ["missing_field", "extra_field", "wrong_type"])
def test_declared_source_binding_shape_cannot_be_partially_projected(corruption: str) -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    resolver = RequirementToCapabilityResolver.governed_fixture(Path(__file__).resolve().parents[4])
    source = next(
        capability
        for capability in resolver.capabilities
        if capability.construct_id == "economic.gdp"
    )
    asset = source.source_assets[0]
    declared = dict(asset.metadata["catalog_fetch_binding"])
    if corruption == "missing_field":
        declared.pop("profile_id")
    elif corruption == "extra_field":
        declared["unrepresented_source_selector"] = "other"
    else:
        declared["metric_id"] = 42
    malformed = source.model_copy(
        update={
            "source_assets": (
                asset.model_copy(update={"metadata": {"catalog_fetch_binding": declared}}),
            )
        }
    )
    payload = _source_candidate_spec(
        resolver=RequirementToCapabilityResolver(capabilities=(malformed,))
    )
    needs, report = project_data_requirement_to_catalog_needs(compiled_requirement_spec=payload)
    assert needs == ()
    assert report["reason_codes"] == ["candidate_source_fetch_binding_invalid"]


def _source_candidate_spec(
    *,
    construct: str = "economic.gdp",
    family: str = "wdi_nominal_gdp_annual",
    population: str = "national_economy",
    resolver: object | None = None,
) -> dict:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    if resolver is None:
        resolver = RequirementToCapabilityResolver.governed_fixture(
            Path(__file__).resolve().parents[4]
        )
    query = RequirementToCapabilityQuery(
        requirement_id="data-requirement:profile:usa-2024:" + construct,
        construct=construct,
        source_family_alias=family,
        entity_scope="country",
        population_filter={"type": population},
        geography="USA",
        time_window={"start": "2024-01-01", "end": "2024-12-31"},
        claim_use="claim_evidence_closeout",
    )
    binding = resolver.resolve(query)
    snapshot = {name: getattr(binding, name) for name in CapabilityBindingSnapshot.model_fields}
    resolution = CapabilityRequirementResolution.model_validate(
        {
            "scope_profile_id": "profile:usa-2024",
            "query": query.model_dump(mode="json", by_alias=True),
            "state": "binding_returned",
            "binding": snapshot,
            "candidate_discovery": resolver.discover_sources(query).model_dump(mode="json"),
        }
    )
    payload = _profiled_spec(
        profile_id="profile:usa-2024", geography="USA", start="2024-01-01", end="2024-12-31"
    ).model_dump(mode="json")
    payload["required_data_families"] = [family]
    payload["scope"]["population"] = population
    payload["metadata"]["scope_profile"].update(
        {"required_constructs": [construct], "population": population, "entity_scope": "country"}
    )
    payload["capability_requirement_resolutions"] = [resolution.model_dump(mode="json")]
    return payload


def _profiled_spec(
    *,
    profile_id: str,
    geography: str,
    start: str,
    end: str,
) -> DataRequirementSpec:
    payload = _spec(
        requirement_id=f"data-requirement:{profile_id}",
        claim_id=f"claim:{profile_id}",
        families=("health_panel",),
    ).model_dump(mode="json")
    payload["scope"].update({"geography": geography, "jurisdiction": geography})
    payload["metadata"] = {
        "scope_profile": {
            "profile_id": profile_id,
            "jurisdiction": geography,
            "time_window": {"start": start, "end": end},
            "time_role": "observation_time",
            "granularity": "annual",
            "required_constructs": ["firm_survival"],
            "candidate_construct_proposals": [],
        }
    }
    return DataRequirementSpec.model_validate(payload)


def _not_established_resolution(
    *,
    profile_id: str,
    geography: str,
    start: str,
    end: str,
    source_family: str,
) -> CapabilityRequirementResolution:
    return CapabilityRequirementResolution.model_validate(
        {
            "scope_profile_id": profile_id,
            "query": {
                "requirement_id": f"data-requirement:{profile_id}:firm_survival",
                "construct": "firm_survival",
                "entity_scope": "firm",
                "population_filter": {"type": "msmes"},
                "geography": geography,
                "time_window": {"start": start, "end": end},
                "claim_use": "claim_evidence_closeout",
                "source_family_alias": source_family,
            },
            "state": "not_established",
            "binding": None,
            "reason_codes": ["capability_resolver_not_established"],
        }
    )


def _spec(
    requirement_id: str,
    claim_id: str,
    families: tuple[str, ...],
) -> DataRequirementSpec:
    return DataRequirementSpec(
        requirement_id=requirement_id,
        claim_id=claim_id,
        claim_family="causal",
        claim_type="causal",
        claim_use="decision_support",
        required_data_families=families,
        scope={
            "population": "msmes",
            "geography": "state_or_region",
            "time": "annual",
            "time_role": "observation_time",
        },
        recency_horizon="P90D",
        lineage_strictness="strict",
        quality_minima={"min_quality_score": 0.8, "min_completeness": 0.95},
        missingness_tolerance=0.05,
        transformation_tolerance="traceable",
        admissibility_predicates=(
            "source_family_matches_compiled_requirement",
            "source_contract_active",
        ),
        mandatory_facets=(
            "source_contract_ref",
            "dictionary_ref",
            "schema_ref",
            "field_refs",
            "unit_refs",
            "geography_refs",
            "time_coverage_refs",
            "freshness_ref",
            "lineage_refs",
            "transformation_refs",
            "quality_assertion_refs",
            "missingness_refs",
            "claim_bindability_refs",
        ),
        facet_refs=("facet:instrument",),
        obligation_refs=("obl:data",),
        concept_spine_refs=("concept:msme",),
        authority_profile_refs=("authority:production",),
    )


def test_fabric_binding_keeps_each_grouped_requirement_scope_independent() -> None:
    allowed = _spec(
        requirement_id="data-requirement:credit:allowed",
        claim_id="claim-credit-allowed",
        families=("credit_program_registry",),
    ).model_copy(
        update={
            "metadata": {
                "source_contract_purpose": "policy_analysis",
                "source_contract_decision_time": "2026-06-01T00:00:00Z",
            }
        }
    )
    unbound = _spec(
        requirement_id="data-requirement:credit:unbound",
        claim_id="claim-credit-unbound",
        families=("credit_program_registry",),
    ).model_copy(
        update={
            "metadata": {
                "source_contract_decision_time": "2026-06-01T00:00:00Z",
            }
        }
    )
    report = build_source_contract_requirement_bindings(
        data_requirement_specs=[allowed, unbound],
        source_contract_candidates=[
            {
                "candidate_ref": "production_data:curated:credit:contract.credit",
                "source_family": "credit_program_registry",
                "present_facets": list(allowed.mandatory_facets),
                "source_contract_validation": _verified_source_contract_validation(),
            }
        ],
    )

    by_requirement = {row["requirement_id"]: row for row in report["source_contract_bindings"]}
    assert by_requirement[allowed.requirement_id]["binding_status"] == "selected"
    assert by_requirement[unbound.requirement_id]["binding_status"] == "rejected"
    assert (
        by_requirement[unbound.requirement_id]["reason_code"] == "source_contract_purpose_missing"
    )
    assert report["summary"]["selected"] == 1
    assert report["summary"]["rejected"] == 1
