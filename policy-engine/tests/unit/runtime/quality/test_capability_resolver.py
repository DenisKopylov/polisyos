from __future__ import annotations

# ruff: noqa: S101
import hashlib
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from polisyos.runtime.http.execution_policy import RuntimeExecutionPolicyResolver
from polisyos.runtime.quality.capability_index import (
    AcquisitionStrategy,
    AuthorityEnvelope,
    CapabilityConflictRecord,
    CapabilityScope,
    CapabilitySourceAsset,
    EvidenceCapability,
    FailureModeNode,
    FreshnessEnvelope,
    QualityScore,
    RightsEnvelope,
)
from polisyos.runtime.quality.capability_resolver import (
    CapabilityConformanceReceipt,
    CapabilityConformanceVerifier,
    CapabilityExecutionResolver,
    CapabilityLiveOperationReceipt,
    CapabilityLiveOperationRegistry,
    RequirementToCapabilityQuery,
    RequirementToCapabilityResolver,
)
from polisyos.runtime.quality.hypothesis_ledger import HypothesisLedger

_DISCOVERY_PROVIDER_RESULT_DIGEST = "sha256:" + "9" * 64


def test_resolver_ranks_exact_observed_before_derived_proxy_and_records_rejections() -> None:
    resolver = RequirementToCapabilityResolver(
        capabilities=(
            _capability(
                capability_id="capability:firm_survival_proxy",
                evidence_mode="proxy_observational",
                identification_mode="proxy_identified",
                trust_tier="derived_proxy",
                construct_validity=0.7,
            ),
            _capability(
                capability_id="capability:firm_survival_exact",
                evidence_mode="observed",
                identification_mode="point_identified",
                trust_tier="authoritative_high_coverage",
                construct_validity=0.95,
            ),
            _capability(
                capability_id="capability:firm_survival_derived",
                evidence_mode="derived",
                identification_mode="partially_identified",
                trust_tier="authoritative_partial_coverage",
                construct_validity=0.9,
            ),
        ),
        capability_index_ref="capability-index:test-fixture",
    )

    result = resolver.resolve(_query())

    assert result.status == "selected_exact"
    assert result.selected_capability_ref == "capability:firm_survival_exact"
    assert result.construct_ref == "construct:firm_survival"
    assert result.capability_index_ref == "capability-index:test-fixture"
    assert {item["capability_ref"] for item in result.rejected_alternatives} == {
        "capability:firm_survival_derived",
        "capability:firm_survival_proxy",
    }
    assert all(item["rejection_reason"] for item in result.rejected_alternatives)
    assert all(item["rejection_severity"] for item in result.rejected_alternatives)


def test_unobserved_construct_returns_owned_acquisition_strategy() -> None:
    resolver = RequirementToCapabilityResolver(
        capabilities=(),
        failure_modes=(
            FailureModeNode(
                failure_id="failure:credit_program_enrollment:UA",
                construct="credit_program_enrollment",
                geography="UA",
                cause_class="data_source_unavailable",
                severity="blocking_governed_pilot",
                owner="team-data-acquisition",
                acquisition_strategy_refs=("acquisition:credit_registry:UA",),
                affected_authority_postures=("governed_pilot", "production"),
                detected_at="2026-05-25",
            ),
        ),
        acquisition_strategies=(
            AcquisitionStrategy(
                strategy_id="acquisition:credit_registry:UA",
                target_construct="credit_program_enrollment",
                owner=("team-data-acquisition", "team-legal-counsel"),
                authority_class="government_official_request",
                estimated_cost="low_dollar_amount",
                estimated_time="30_days",
                prerequisites=("legal_use_scope_review",),
                resulting_authority_envelope={
                    "governed_pilot": "admissible_after_review",
                    "production": "admissible_after_construct_validity_review",
                },
                contact_path="ops://team-data-acquisition#acquisitions",
            ),
        ),
        capability_index_ref="capability-index:test-fixture",
    )

    result = resolver.resolve(
        _query(
            requirement_id="data-requirement:credit-enrollment",
            construct="credit_program_enrollment",
            entity_scope="firm_or_program",
        )
    )

    assert result.status == "blocked_acquisition_required"
    assert result.selected_capability_ref is None
    assert "acquisition_required" in result.blocked_reasons
    assert result.acquisition_strategies[0]["strategy_id"] == "acquisition:credit_registry:UA"


def test_resolver_does_not_fabricate_credit_strategies_when_index_records_are_missing() -> None:
    resolver = RequirementToCapabilityResolver(
        capabilities=(),
        failure_modes=(
            FailureModeNode(
                failure_id="failure:credit_program_enrollment:UA",
                construct="credit_program_enrollment",
                geography="UA",
                cause_class="construct_not_observed",
                severity="blocking_production",
                owner="team-data-acquisition",
                acquisition_strategy_refs=(
                    "acquisition:acquire_from_nbu_registry",
                    "acquisition:derive_proxy_from_tax_relief_records",
                    "acquisition:simulation_only_dynamic_treatment",
                ),
                affected_authority_postures=("production",),
                detected_at="2026-05-25",
                status="blocked_construct_not_observed",
                gap_type="construct_gap",
            ),
        ),
        acquisition_strategies=(),
        capability_index_ref="capability-index:missing-strategies",
    )

    result = resolver.resolve(
        _query(
            requirement_id="data-requirement:credit-enrollment",
            construct="credit_program_enrollment",
            entity_scope="firm_or_program",
            authority_level="production",
        )
    )

    assert result.status == "blocked_construct_not_observed"
    assert result.acquisition_strategies == ()


def test_construct_conflict_marker_survives_resolver_selection() -> None:
    resolver = RequirementToCapabilityResolver(
        capabilities=(_capability(capability_id="capability:firm_survival_exact"),),
        conflicts=(
            CapabilityConflictRecord(
                conflict_id="conflict:firm_survival:empirical",
                construct="firm_survival",
                geography="UA",
                conflict_class="empirical",
                conflict_resolution_route="new_evidence",
                capability_refs=("capability:firm_survival_exact",),
            ),
        ),
        capability_index_ref="capability-index:test-fixture",
    )

    result = resolver.resolve(_query())

    assert result.status == "selected_with_conflict_marker"
    assert result.authority_envelope_result == "contested"
    assert result.conflict_markers[0]["conflict_id"] == "conflict:firm_survival:empirical"
    assert result.satisfies_claim_evidence is False


def test_population_filter_mismatch_is_rejected_before_selection() -> None:
    resolver = RequirementToCapabilityResolver(
        capabilities=(
            _capability(
                capability_id="capability:firm_survival_households",
                population="households",
            ),
        ),
        capability_index_ref="capability-index:test-fixture",
    )

    result = resolver.resolve(_query(population_filter={"type": "msme"}))

    assert result.status.startswith("blocked_")
    assert result.selected_capability_ref is None
    assert result.rejected_alternatives[0]["capability_ref"] == (
        "capability:firm_survival_households"
    )
    assert result.rejected_alternatives[0]["rejection_reason"] == ("population_filter_mismatch")
    assert result.rejected_alternatives[0]["rejection_severity"] == "hard"


def test_llm_candidate_cannot_satisfy_selected_exact() -> None:
    ledger = HypothesisLedger.model_validate(
        {
            "run_id": "run-phase4",
            "job_id": "job-phase4",
            "entries": [
                {
                    "candidate_id": "candidate:llm-credit-registry",
                    "candidate_ref": "candidate:capability:credit_program_registry",
                    "source_class": "llm_candidate",
                    "candidate_kind": "candidate_capability",
                    "target_authority_slots": ["data_authority"],
                    "tool_refs": ["tool:formulator"],
                    "repair_decision_lineage": ["repair:phase4"],
                    "prompt_fingerprint": "sha256:phase4",
                    "content": {
                        "construct": "credit_program_enrollment",
                        "capability_ref": "capability:llm_credit_registry",
                    },
                }
            ],
        }
    )
    resolver = RequirementToCapabilityResolver(
        capabilities=(
            _capability(
                capability_id="capability:llm_credit_registry",
                construct="credit_program_enrollment",
                modality=("llm_candidate",),
                evidence_mode="candidate_unverified",
                source_assets=(),
                metadata={"llm_derived_construct": True, "producer_backed": False},
            ),
        ),
        capability_index_ref="capability-index:test-fixture",
    )

    result = resolver.resolve(
        _query(
            requirement_id="data-requirement:credit-enrollment",
            construct="credit_program_enrollment",
            entity_scope="firm_or_program",
        ),
        hypothesis_ledger=ledger,
    )

    assert result.status.startswith("blocked_")
    assert result.status not in {"selected_exact", "selected_derived"}
    assert result.satisfies_claim_evidence is False
    assert result.reviewer_queue[0]["admission_state"] == "candidate_unverified"
    assert result.reviewer_queue[0]["candidate_ref"] == (
        "candidate:capability:credit_program_registry"
    )
    assert result.rejected_alternatives[0]["rejection_reason"] == "llm_candidate_unverified"


@pytest.mark.property
@settings(max_examples=35, suppress_health_check=[HealthCheck.too_slow])
@given(
    construct=st.sampled_from(
        ["firm_survival", "credit_program_enrollment", "regional_displacement_pressure"]
    ),
    geography=st.sampled_from(["UA", "PL"]),
    authority_level=st.sampled_from(["research", "governed_pilot", "production"]),
)
def test_every_query_returns_selected_or_typed_blocked_with_reason(
    construct: str,
    geography: str,
    authority_level: str,
) -> None:
    resolver = RequirementToCapabilityResolver.governed_fixture()

    result = resolver.resolve(
        _query(
            requirement_id=f"data-requirement:{construct}:{geography}:{authority_level}",
            construct=construct,
            geography=geography,
            authority_level=authority_level,
        )
    )

    assert result.status.startswith(("selected_", "blocked_"))
    assert result.blocked_reasons or result.binding_reasons
    assert result.status != "blocked"


def test_default_fixture_is_removed_from_production_resolution_path() -> None:
    with pytest.raises(RuntimeError, match="governed capability index"):
        RequirementToCapabilityResolver.default_fixture()


class _OperationRegistry(CapabilityLiveOperationRegistry):
    def __init__(self, receipt: CapabilityLiveOperationReceipt | None) -> None:
        self._receipt = receipt

    def resolve_operation(self, capability_ref: str) -> CapabilityLiveOperationReceipt | None:
        return self._receipt


class _ConformanceVerifier(CapabilityConformanceVerifier):
    def __init__(self, receipt: CapabilityConformanceReceipt | None) -> None:
        self._receipt = receipt

    def verify_conformance(
        self,
        *,
        capability_ref: str,
        operation: CapabilityLiveOperationReceipt,
        observed_at: datetime,
    ) -> CapabilityConformanceReceipt | None:
        return self._receipt


def _operation_receipt(*, requested_profile: str | None = None) -> CapabilityLiveOperationReceipt:
    content = {
        "capability_ref": "capability:method:generated",
        "operation_ref": "operation:method:generated",
        "requested_profile": requested_profile,
        "producer_ref": "operation-registry:owner",
        "snapshot_ref": "operation-registry:snapshot:test",
        "snapshot_digest": "sha256:" + "1" * 64,
        "provenance_refs": ("operation-registry:snapshot:test",),
    }
    return CapabilityLiveOperationReceipt(
        **content,
        operation_digest="sha256:" + _test_content_digest(content),
    )


def _conformance_receipt(
    operation: CapabilityLiveOperationReceipt,
    *,
    valid_until: datetime = datetime(2026, 8, 26, tzinfo=UTC),
) -> CapabilityConformanceReceipt:
    content = {
        "capability_ref": operation.capability_ref,
        "operation_ref": operation.operation_ref,
        "operation_digest": operation.operation_digest,
        "conformance_ref": "conformance:method:generated",
        "conformance_passed": True,
        "valid_until": valid_until,
        "producer_ref": "conformance-verifier:owner",
        "snapshot_ref": "conformance-verifier:snapshot:test",
        "snapshot_digest": "sha256:" + "2" * 64,
        "provenance_refs": ("conformance-verifier:snapshot:test",),
    }
    return CapabilityConformanceReceipt(
        **content,
        conformance_digest="sha256:" + _test_content_digest(content),
    )


def _test_content_digest(value: object) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def test_execution_requires_operation_conformance_and_current_policy() -> None:
    policy = RuntimeExecutionPolicyResolver(
        default_profile="production",
        worker_backend="external",
        state_store_backend="postgres",
        sqlite_path=":memory:",
        postgres_dsn="postgresql://runtime",
    )
    operation = _operation_receipt(requested_profile="dev")
    conformance = _conformance_receipt(operation)
    resolver = CapabilityExecutionResolver(
        operation_registry=_OperationRegistry(operation),
        conformance_verifier=_ConformanceVerifier(conformance),
        policy_resolver=policy,
    )

    result = resolver.resolve(
        capability_ref="capability:method:generated",
        producer_ref="execution:method-registry",
        provenance_refs=("registry:operations",),
        discovery_provider_result_digest=_DISCOVERY_PROVIDER_RESULT_DIGEST,
        observed_at=datetime(2026, 8, 25, tzinfo=UTC),
    )

    assert result.state == "policy_disabled"
    assert "execution_profile_downgrade_forbidden" in result.reason_codes
    assert result.operation_ref == "operation:method:generated"
    assert result.conformance_ref == "conformance:method:generated"
    assert result.policy_ref is None


def test_execution_rejects_expired_conformance_receipt() -> None:
    policy = RuntimeExecutionPolicyResolver(
        default_profile="dev",
        worker_backend="embedded",
        state_store_backend="sqlite",
        sqlite_path=":memory:",
        postgres_dsn=None,
    )
    operation = _operation_receipt()
    conformance = _conformance_receipt(
        operation,
        valid_until=datetime(2026, 8, 24, tzinfo=UTC),
    )
    resolver = CapabilityExecutionResolver(
        operation_registry=_OperationRegistry(operation),
        conformance_verifier=_ConformanceVerifier(conformance),
        policy_resolver=policy,
    )

    result = resolver.resolve(
        capability_ref="capability:method:generated",
        producer_ref="execution:method-registry",
        provenance_refs=("registry:operations",),
        discovery_provider_result_digest=_DISCOVERY_PROVIDER_RESULT_DIGEST,
        observed_at=datetime(2026, 8, 25, tzinfo=UTC),
    )

    assert result.state == "conformance_failed"
    assert result.reason_codes == ("conformance_expired",)


def test_execution_rejects_empty_discovery_provider_result_digest() -> None:
    policy = RuntimeExecutionPolicyResolver(
        default_profile="dev",
        worker_backend="embedded",
        state_store_backend="sqlite",
        sqlite_path=":memory:",
        postgres_dsn=None,
    )
    resolver = CapabilityExecutionResolver(
        operation_registry=None,
        conformance_verifier=None,
        policy_resolver=policy,
    )

    with pytest.raises(ValueError, match="provider result digest"):
        resolver.resolve(
            capability_ref="capability:method:generated",
            producer_ref="execution:method-registry",
            provenance_refs=("registry:operations",),
            discovery_provider_result_digest="",
            observed_at=datetime(2026, 8, 25, tzinfo=UTC),
        )


def test_execution_does_not_fall_back_from_discovery_metadata() -> None:
    policy = RuntimeExecutionPolicyResolver(
        default_profile="dev",
        worker_backend="embedded",
        state_store_backend="sqlite",
        sqlite_path=":memory:",
        postgres_dsn=None,
    )
    resolver = CapabilityExecutionResolver(
        operation_registry=None,
        conformance_verifier=None,
        policy_resolver=policy,
    )

    result = resolver.resolve(
        capability_ref="capability:source:metadata-only",
        producer_ref="execution:source-registry",
        provenance_refs=("fabric:best-effort-metadata",),
        discovery_provider_result_digest=_DISCOVERY_PROVIDER_RESULT_DIGEST,
        observed_at=datetime(2026, 8, 25, tzinfo=UTC),
    )

    assert result.state == "not_established"
    assert result.reason_codes == ("live_operation_registry_not_established",)


def test_raw_registration_sequence_is_not_an_execution_producer() -> None:
    policy = RuntimeExecutionPolicyResolver(
        default_profile="dev",
        worker_backend="embedded",
        state_store_backend="sqlite",
        sqlite_path=":memory:",
        postgres_dsn=None,
    )
    with pytest.raises(TypeError, match="registrations"):
        CapabilityExecutionResolver(  # type: ignore[call-arg]
            registrations=(),
            policy_resolver=policy,
        )


def test_content_mutated_operation_receipt_cannot_become_executable() -> None:
    policy = RuntimeExecutionPolicyResolver(
        default_profile="dev",
        worker_backend="embedded",
        state_store_backend="sqlite",
        sqlite_path=":memory:",
        postgres_dsn=None,
    )
    operation = _operation_receipt().model_copy(
        update={"operation_ref": "operation:method:mutated"}
    )
    resolver = CapabilityExecutionResolver(
        operation_registry=_OperationRegistry(operation),
        conformance_verifier=_ConformanceVerifier(None),
        policy_resolver=policy,
    )

    result = resolver.resolve(
        capability_ref="capability:method:generated",
        producer_ref="execution:method-registry",
        provenance_refs=("registry:operations",),
        discovery_provider_result_digest=_DISCOVERY_PROVIDER_RESULT_DIGEST,
        observed_at=datetime(2026, 8, 25, tzinfo=UTC),
    )

    assert result.state == "not_established"
    assert result.reason_codes == ("operation_receipt_content_mismatch",)


def test_content_mutated_conformance_receipt_cannot_become_executable() -> None:
    policy = RuntimeExecutionPolicyResolver(
        default_profile="dev",
        worker_backend="embedded",
        state_store_backend="sqlite",
        sqlite_path=":memory:",
        postgres_dsn=None,
    )
    operation = _operation_receipt()
    conformance = _conformance_receipt(operation).model_copy(
        update={"conformance_ref": "conformance:method:mutated"}
    )
    resolver = CapabilityExecutionResolver(
        operation_registry=_OperationRegistry(operation),
        conformance_verifier=_ConformanceVerifier(conformance),
        policy_resolver=policy,
    )

    result = resolver.resolve(
        capability_ref="capability:method:generated",
        producer_ref="execution:method-registry",
        provenance_refs=("registry:operations",),
        discovery_provider_result_digest=_DISCOVERY_PROVIDER_RESULT_DIGEST,
        observed_at=datetime(2026, 8, 25, tzinfo=UTC),
    )

    assert result.state == "not_established"
    assert result.reason_codes == ("conformance_receipt_content_mismatch",)


def test_verified_operation_conformance_and_policy_are_executable() -> None:
    policy = RuntimeExecutionPolicyResolver(
        default_profile="dev",
        worker_backend="embedded",
        state_store_backend="sqlite",
        sqlite_path=":memory:",
        postgres_dsn=None,
    )
    operation = _operation_receipt()
    conformance = _conformance_receipt(operation)
    resolver = CapabilityExecutionResolver(
        operation_registry=_OperationRegistry(operation),
        conformance_verifier=_ConformanceVerifier(conformance),
        policy_resolver=policy,
    )

    result = resolver.resolve(
        capability_ref="capability:method:generated",
        producer_ref="execution:method-registry",
        provenance_refs=("discovery:index",),
        discovery_provider_result_digest=_DISCOVERY_PROVIDER_RESULT_DIGEST,
        observed_at=datetime(2026, 8, 25, tzinfo=UTC),
    )

    assert result.state == "executable"
    assert result.operation_ref == "operation:method:generated"
    assert result.conformance_ref == "conformance:method:generated"
    assert result.policy_ref.startswith("runtime-execution-policy:sha256:")
    assert result.discovery_provider_result_digest == _DISCOVERY_PROVIDER_RESULT_DIGEST
    assert "operation-registry:snapshot:test" in result.provenance_refs
    assert "conformance-verifier:snapshot:test" in result.provenance_refs


def test_cross_modal_traceability_uses_same_construct_and_capability_index_ref() -> None:
    resolver = RequirementToCapabilityResolver(
        capabilities=(
            _capability(
                capability_id="capability:firm_survival_data",
                modality=("fabric_data",),
                evidence_mode="observed",
            ),
            _capability(
                capability_id="capability:firm_survival_scholar",
                modality=("scholar_claim",),
                evidence_mode="scholarly_causal_support",
                entity_scope="construct_pair",
            ),
        ),
        capability_index_ref="capability-index:test-fixture",
    )

    data = resolver.resolve(
        _query(required_modalities=("fabric_data",), claim_use="claim_evidence_closeout")
    )
    scholar = resolver.resolve(
        _query(
            required_modalities=("scholar_claim",),
            required_evidence_modes=("scholarly_causal_support",),
            claim_use="method_support",
            entity_scope="construct_pair",
        )
    )

    assert data.construct_ref == scholar.construct_ref == "construct:firm_survival"
    assert (
        data.capability_index_ref
        == scholar.capability_index_ref
        == ("capability-index:test-fixture")
    )


def test_required_scenario_family_mapping_reexport_is_absent() -> None:
    import polisyos.core.contracts as contracts
    import polisyos.runtime.quality.capability_resolver as resolver_module

    assert not hasattr(contracts, "REQUIRED_SCENARIO_FAMILY_CONSTRUCT_MAPPINGS")
    assert "GOVERNED_CAPABILITY_ROWS_PATH" not in resolver_module.__all__


def _query(**overrides: Any) -> RequirementToCapabilityQuery:
    payload: dict[str, Any] = {
        "requirement_id": "data-requirement:firm-survival",
        "construct": "firm_survival",
        "entity_scope": "firm",
        "population_filter": {"type": "msme"},
        "geography": "UA",
        "time_window": {"start": "2022-02-01", "end": None},
        "authority_level": "governed_pilot",
        "claim_use": "claim_evidence_closeout",
        "required_evidence_modes": ("observed", "derived", "proxy_observational"),
        "forbidden_evidence_modes": ("simulation_only", "candidate_unverified"),
    }
    payload.update(overrides)
    return RequirementToCapabilityQuery.model_validate(payload)


def _capability(
    *,
    capability_id: str = "capability:firm_survival_exact",
    construct: str = "firm_survival",
    modality: tuple[str, ...] = ("fabric_data",),
    evidence_mode: str = "observed",
    geography: str = "UA",
    entity_scope: str = "firm",
    identification_mode: str = "point_identified",
    trust_tier: str = "authoritative_high_coverage",
    construct_validity: float = 0.95,
    population: str = "registered_firms",
    source_assets: tuple[CapabilitySourceAsset, ...] | None = None,
    metadata: dict[str, Any] | None = None,
) -> EvidenceCapability:
    assets = source_assets
    if assets is None:
        assets = (
            CapabilitySourceAsset(
                ref=f"asset:{capability_id}",
                source_layer="L4",
                asset_type="parquet",
                role="observation",
            ),
        )
    return EvidenceCapability(
        capability_id=capability_id,
        construct=construct,
        modality=modality,
        evidence_mode=evidence_mode,
        concept_spine_refs=(f"concept:{construct}",),
        scope=CapabilityScope(
            geography=geography,
            entity_scope=entity_scope,
            population=population,
            schema_regime="ukraine_schema_v2",
            time_start="2022-02-01",
        ),
        identification_mode=identification_mode,
        trust_tier=trust_tier,
        quality_score=QualityScore(
            composite=construct_validity,
            breakdown={"construct_validity": construct_validity},
        ),
        source_assets=assets,
        authority_envelope=AuthorityEnvelope(
            research="admissible",
            governed_pilot="admissible",
            production="admissible",
            authoritative_for=("claim_evidence",),
        ),
        lineage_refs=(f"lineage:{capability_id}",),
        freshness_envelope=FreshnessEnvelope(freshness_class="fresh_for_governed_pilot"),
        rights_envelope=RightsEnvelope(access_class="government_administrative"),
        metadata=metadata or {},
    )


@pytest.mark.parametrize(
    ("construct", "population", "capability_ref", "indicator"),
    [
        (
            "economic.gdp",
            "national_economy",
            "capability:worldbank_wdi_nominal_gdp_source_candidate",
            "NY.GDP.MKTP.CD",
        ),
        (
            "labor.unemployment_rate",
            "total_labor_force",
            "capability:worldbank_wdi_unemployment_source_candidate",
            "SL.UEM.TOTL.ZS",
        ),
    ],
)
def test_governed_source_discovery_is_separate_from_claim_authority(
    construct: str,
    population: str,
    capability_ref: str,
    indicator: str,
) -> None:
    resolver = RequirementToCapabilityResolver.governed_fixture()
    query = _query(
        construct=construct,
        entity_scope="country",
        population_filter={"type": population},
        geography="USA",
        time_window={"start": "2024-01-01", "end": "2024-12-31"},
    )
    before = resolver.resolve(query).model_dump(mode="json")
    assert before["status"].startswith("blocked_")
    assert before["satisfies_claim_evidence"] is False
    discovery = resolver.discover_sources(query)
    assert discovery.query == query
    assert discovery.purpose == "candidate_source_discovery"
    assert discovery.state == "candidates_returned"
    assert discovery.satisfies_claim_evidence is False
    assert discovery.requires_native_source_admission is True
    assert len(discovery.candidates) == 1
    candidate = discovery.candidates[0]
    assert candidate.capability_ref == capability_ref
    assert candidate.construct_ref == f"construct:{construct}"
    assert candidate.scope["population"] == population
    assert candidate.source_assets[0]["metadata"]["indicator_id"] == indicator
    assert candidate.descriptor["rights_envelope"]["claim_evidence_use_allowed"] is False
    assert candidate.descriptor["capability_lifecycle"]["state"] == "draft"
    assert candidate.source_assets[0]["metadata"]["source_release"] == "not_established"
    assert resolver.resolve(query).model_dump(mode="json") == before


@pytest.mark.parametrize("mismatch", ["population", "geography", "entity", "time"])
def test_source_discovery_rejects_known_scope_mismatch(mismatch: str) -> None:
    governed = RequirementToCapabilityResolver.governed_fixture()
    source = next(row for row in governed.capabilities if row.construct_id == "economic.gdp")
    scope = source.scope.model_dump(mode="python")
    scope.update({"geography": "USA", "time_start": "2024-01-01", "time_end": "2024-12-31"})
    if mismatch == "geography":
        scope["geography"] = "DE"
    elif mismatch == "time":
        scope.update({"time_start": "2022-01-01", "time_end": "2022-12-31"})
    source = source.model_copy(update={"scope": CapabilityScope.model_validate(scope)})
    resolver = RequirementToCapabilityResolver(capabilities=(source,))
    query = _query(
        construct="economic.gdp",
        entity_scope="firm" if mismatch == "entity" else "country",
        population_filter={
            "type": "households" if mismatch == "population" else "national_economy"
        },
        geography="USA",
        time_window={"start": "2024-01-01", "end": "2024-12-31"},
    )
    result = resolver.discover_sources(query)
    assert result.state == "no_match"
    assert result.candidates == ()
    assert len(result.rejected_candidates) == 1
    assert (
        result.rejected_candidates[0]["rejection_reason"]
        == {
            "population": "population_filter_mismatch",
            "geography": "geography_mismatch",
            "entity": "entity_scope_mismatch",
            "time": "time_window_outside_claim",
        }[mismatch]
    )
    assert result.satisfies_claim_evidence is False


def test_source_discovery_unknown_scope_stays_explicit_candidate_limitation() -> None:
    resolver = RequirementToCapabilityResolver.governed_fixture()
    result = resolver.discover_sources(
        _query(
            construct="economic.gdp",
            entity_scope="entity",
            population_filter={"type": "scenario_population"},
            geography="scenario_geography",
            time_window={},
        )
    )
    assert len(result.candidates) == 1
    assert set(result.candidates[0].limitations) >= {
        "requirement_entity_scope_not_established",
        "requirement_population_not_established",
        "requirement_geography_not_established",
        "requirement_time_coverage_not_established",
        "source_time_coverage_not_established",
    }
    assert result.query.entity_scope == "entity"
    assert result.query.population_filter == {"type": "scenario_population"}
    assert result.requires_native_source_admission is True


@pytest.mark.parametrize("mutation", ["descriptor", "claim", "admission"])
def test_source_discovery_wire_tampering_refuses(mutation: str) -> None:
    from polisyos.core.contracts.capability_resolution import CapabilitySourceDiscoveryResult

    result = RequirementToCapabilityResolver.governed_fixture().discover_sources(
        _query(
            construct="economic.gdp",
            entity_scope="country",
            population_filter={"type": "national_economy"},
            geography="USA",
            time_window={"start": "2024-01-01", "end": "2024-12-31"},
        )
    )
    wire = result.model_dump(mode="json")
    if mutation == "descriptor":
        wire["candidates"][0]["descriptor"]["source_assets"][0]["metadata"]["indicator_id"] = (
            "wrong-indicator"
        )
    elif mutation == "claim":
        wire["satisfies_claim_evidence"] = True
    else:
        wire["requires_native_source_admission"] = False
    with pytest.raises(ValueError):
        CapabilitySourceDiscoveryResult.model_validate(wire)


@pytest.mark.parametrize(
    ("source_change", "reason"),
    [
        ({"jurisdiction": "GBR"}, "jurisdiction_mismatch"),
        ({"time_start": "2024-06-01"}, "time_window_not_covered"),
        ({"time_end": "2024-06-30"}, "time_window_not_covered"),
    ],
)
def test_candidate_discovery_checks_jurisdiction_and_full_known_interval(
    source_change: dict[str, str],
    reason: str,
) -> None:
    original = RequirementToCapabilityResolver.governed_fixture()
    source = next(row for row in original.capabilities if row.construct_id == "economic.gdp")
    source = source.model_copy(
        update={
            "scope": CapabilityScope.model_validate(
                {**source.scope.model_dump(mode="python"), **source_change}
            )
        }
    )
    resolver = RequirementToCapabilityResolver(capabilities=(source,))
    query = _query(
        construct="economic.gdp",
        entity_scope="country",
        population_filter={"type": "national_economy"},
        geography="USA",
        time_window={"start": "2024-01-01", "end": "2024-12-31"},
    )
    authority_before = resolver.resolve(query).model_dump(mode="json")
    result = resolver.discover_sources(query)
    assert result.state == "no_match"
    assert result.candidates == ()
    assert result.rejected_candidates[0]["rejection_reason"] == reason
    assert resolver.resolve(query).model_dump(mode="json") == authority_before


@pytest.mark.parametrize(
    ("source_window", "query_window", "reason"),
    [
        (
            {"time_start": "0000-garbage", "time_end": "9999-garbage"},
            None,
            "source_time_window_invalid",
        ),
        ({"time_start": "2024-02-30"}, None, "source_time_window_invalid"),
        (
            {"time_start": "2025-01-01", "time_end": "2023-01-01"},
            None,
            "source_time_window_inverted",
        ),
        ({}, {"start": "not-a-date", "end": "2024-12-31"}, "requirement_time_window_invalid"),
        ({}, {"start": "2025-01-01", "end": "2024-12-31"}, "requirement_time_window_inverted"),
    ],
)
def test_candidate_time_coverage_refuses_malformed_or_inverted_calendar_windows(
    source_window: dict[str, str],
    query_window: dict[str, str] | None,
    reason: str,
) -> None:
    original = RequirementToCapabilityResolver.governed_fixture()
    source = next(row for row in original.capabilities if row.construct_id == "economic.gdp")
    source = source.model_copy(
        update={
            "scope": CapabilityScope.model_validate(
                {**source.scope.model_dump(mode="python"), **source_window}
            )
        }
    )
    resolver = RequirementToCapabilityResolver(capabilities=(source,))
    query = _query(
        construct="economic.gdp",
        entity_scope="country",
        population_filter={"type": "national_economy"},
        geography="USA",
        time_window=query_window or {"start": "2024-01-01", "end": "2024-12-31"},
    )
    result = resolver.discover_sources(query)
    assert result.state == "no_match"
    assert result.rejected_candidates[0]["rejection_reason"] == reason


def test_candidate_calendar_coverage_is_semantic_not_lexicographic() -> None:
    original = RequirementToCapabilityResolver.governed_fixture()
    source = next(row for row in original.capabilities if row.construct_id == "economic.gdp")
    source = source.model_copy(
        update={
            "scope": CapabilityScope.model_validate(
                {
                    **source.scope.model_dump(mode="python"),
                    "time_start": "2024-W01-1",
                    "time_end": "2024-12-31",
                }
            )
        }
    )
    result = RequirementToCapabilityResolver(capabilities=(source,)).discover_sources(
        _query(
            construct="economic.gdp",
            entity_scope="country",
            population_filter={"type": "national_economy"},
            geography="USA",
            time_window={"start": "2024-01-01", "end": "2024-12-31"},
        )
    )
    assert len(result.candidates) == 1
    assert "source_time_coverage_not_established" not in result.candidates[0].limitations
    assert result.satisfies_claim_evidence is False
