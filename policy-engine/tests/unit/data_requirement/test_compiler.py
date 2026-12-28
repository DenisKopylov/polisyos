from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import textwrap
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

import polisyos.data_requirement.compiler as compiler_module
from polisyos.core.contracts.capability_resolution import RequirementToCapabilityQuery
from polisyos.core.contracts.runtime import UniversalAuthorityProfile
from polisyos.data_requirement import (
    DATA_REQUIREMENT_BASIS_SCHEMA_VERSION,
    DATA_REQUIREMENT_COMPILATION_SCHEMA_VERSION,
    DATA_REQUIREMENT_SPEC_SCHEMA_VERSION,
    CompiledModelInputRequirement,
    DataRequirementBasisResolution,
    DataRequirementCompilationReport,
    DataRequirementCompilationReportV1,
    DataRequirementCompiler,
    DataRequirementScope,
    DataRequirementSpec,
    data_requirement_compilation_audit_surface,
    data_requirement_compilation_event_ref,
    parse_data_requirement_compilation_report,
    write_data_requirement_compilation_report,
)
from polisyos.ir.governance.policy_composition import PolicyLayerLevel
from polisyos.ir.governance.problem_frame import ProblemDomain
from polisyos.obligation_graph import ComplexityBudget, compile_obligation_graph
from polisyos.obligation_rules import build_seed_obligation_rule_catalog
from polisyos.policy_grammar import (
    PolicyGrammarCompiler,
    PolicyGrammarConceptSpineRefs,
    PolicyGrammarIntent,
    facet_snapshots_for_obligation_graph,
)

NOW = datetime(2026, 5, 23, 12, 0, tzinfo=UTC)


def test_compiled_model_input_requirement_facade_preserves_owner_identity() -> None:
    from polisyos.data_requirement.model_input_requirements import (
        CompiledModelInputRequirement as OwnerCompiledModelInputRequirement,
    )

    assert CompiledModelInputRequirement is OwnerCompiledModelInputRequirement


class _FakeCapabilityBinding:
    def __init__(self, *, query: RequirementToCapabilityQuery, capability_index_ref: str) -> None:
        self.schema_version = "policyos.capability_binding_result.v1"
        self.rule_version_ref = "test-capability-resolver-port"
        self.requirement_id = query.requirement_id
        self.status = (
            "blocked_acquisition_required"
            if query.construct == "credit_program_enrollment"
            else "selected_derived"
        )
        self.selected_capability_ref = (
            None if self.status.startswith("blocked_") else f"capability:{query.construct}:test"
        )
        self.construct_ref = f"construct:{query.construct}"
        self.capability_index_ref = capability_index_ref
        self.authority_level = query.authority_level
        self.authority_envelope_result = (
            "blocked" if self.status.startswith("blocked_") else "limited"
        )
        self.binding_reasons = ("construct_match",)
        self.blocked_reasons = (
            ("acquisition_required",) if self.status.startswith("blocked_") else ()
        )
        self.limitations = ()
        self.acquisition_strategies = ()
        self.rejected_alternatives = (
            {
                "capability_ref": f"capability:{query.construct}:rejected",
                "rejection_reason": "lower_ranked_test_candidate",
                "rejection_severity": "soft",
            },
        )
        self.conflict_markers = ()


class _FakeCapabilityResolver:
    def __init__(self, *, capability_index_ref: str) -> None:
        self.capability_index_ref = capability_index_ref

    def resolve(self, query: RequirementToCapabilityQuery) -> _FakeCapabilityBinding:
        return _FakeCapabilityBinding(
            query=RequirementToCapabilityQuery.model_validate(query),
            capability_index_ref=self.capability_index_ref,
        )


def _fake_resolver(
    *,
    capability_index_ref: str = "capability-index:test-port",
) -> _FakeCapabilityResolver:
    return _FakeCapabilityResolver(capability_index_ref=capability_index_ref)


class _RecordingCapabilityResolver(_FakeCapabilityResolver):
    def __init__(self, *, capability_index_ref: str = "capability-index:recording") -> None:
        super().__init__(capability_index_ref=capability_index_ref)
        self.queries: list[RequirementToCapabilityQuery] = []

    def resolve(self, query: RequirementToCapabilityQuery) -> _FakeCapabilityBinding:
        normalized = RequirementToCapabilityQuery.model_validate(query)
        self.queries.append(normalized)
        return _FakeCapabilityBinding(
            query=normalized,
            capability_index_ref=self.capability_index_ref,
        )


def test_compiler_report_ref_uses_collision_resistant_public_constructor() -> None:
    report = DataRequirementCompiler().compile_for_claim_ledger(
        run_id="Scenario_Generic_cycle_problem",
        scenario_id="generic_cycle_problem",
        claim_ledger={"claims": []},
        facet_snapshots=(),
    )

    expected_ref = data_requirement_compilation_event_ref("Scenario_Generic_cycle_problem")
    assert expected_ref == "event://data-requirement/Scenario_Generic_cycle_problem"
    assert report.producer_report_ref == expected_ref
    assert report.runtime_event_ref == expected_ref
    assert (
        DataRequirementCompilationReport(
            run_id="Scenario_Generic_cycle_problem"
        ).producer_report_ref
        == expected_ref
    )
    assert data_requirement_compilation_event_ref("run a") == "event://data-requirement/run%20a"
    assert data_requirement_compilation_event_ref("run/a") == "event://data-requirement/run%2Fa"
    assert data_requirement_compilation_event_ref(
        "run/a"
    ) != data_requirement_compilation_event_ref("run-a")
    assert data_requirement_compilation_event_ref("café") == "event://data-requirement/caf%C3%A9"
    assert data_requirement_compilation_event_ref("Run") != data_requirement_compilation_event_ref(
        "run"
    )
    with pytest.raises(ValueError, match="data_requirement_run_id_missing"):
        data_requirement_compilation_event_ref("")
    with pytest.raises(ValueError, match="data_requirement_run_id_missing"):
        data_requirement_compilation_event_ref(None)  # type: ignore[arg-type]


def test_compiler_emits_claim_bound_data_requirement_specs_from_synthetic_consumer_input() -> None:
    case, facets, graph, claim_ledger = _compiled_msme_credit_case()

    report = DataRequirementCompiler(capability_resolver=_fake_resolver()).compile_for_claim_ledger(
        run_id="run-msme-credit",
        scenario_id="ukraine_msme_wartime_credit_support",
        claim_ledger=claim_ledger,
        facet_snapshots=facets,
        obligation_graph=graph,
        authority_profile_refs=(case.authority_profile.profile_id,),
    )

    required_families = {family for spec in report.specs for family in spec.required_data_families}
    assert report.schema_version == DATA_REQUIREMENT_COMPILATION_SCHEMA_VERSION
    assert report.requirement_basis.schema_version == DATA_REQUIREMENT_BASIS_SCHEMA_VERSION
    assert isinstance(report.requirement_basis, DataRequirementBasisResolution)
    assert report.requirement_basis.state == "established"
    assert report.requirement_basis.source == "governed_capability_resolution"
    assert report.requirement_basis.basis_grade == "recomputed"
    assert report.requirement_basis.reason_codes == ("governed_capability_basis_resolved",)
    assert report.producer_report_ref == report.runtime_event_ref
    assert report.producer_report_ref.startswith("event://data-requirement/")
    assert report.scenario_id in " ".join(report.subject_refs)
    assert report.input_content_hash.startswith("sha256:")
    assert report.rule_version_refs
    assert report.capability_reality_label == "implemented"
    assert report.pattern_refs == ("P02", "P04", "P05", "P08", "P12", "P14", "P37", "P38")
    assert graph.blocking_frontier == ()
    assert graph.candidate_frontier
    obligation_selection = report.metadata["obligation_selection"]
    assert obligation_selection["source_basis_status"] == "not_established"
    assert obligation_selection["unselected_mandatory_ids"] is None
    assert obligation_selection["candidate_frontier_count"] == len(graph.candidate_frontier)
    assert "obligation_facet_source_not_established" in obligation_selection["issues"]
    assert {
        "production_msme_panel",
        "credit_program_registry",
        "regional_displacement_indicators",
    } <= required_families
    resolver_bindings = [
        spec.metadata.get("capability_binding")
        for spec in report.specs
        if spec.metadata.get("capability_binding")
    ]
    assert {binding["construct_ref"] for binding in resolver_bindings} >= {
        "construct:firm_survival",
        "construct:credit_program_enrollment",
        "construct:regional_displacement_pressure",
    }
    assert all(binding["capability_index_ref"] for binding in resolver_bindings)
    assert all(
        spec.metadata.get("scenario_family_authority_status") == "sunset_projection_only"
        for spec in report.specs
    )
    assert all(
        "scenario_family_authority_lookup" in spec.metadata.get("may_not_use_for", ())
        for spec in report.specs
    )
    assert all(spec.schema_version == DATA_REQUIREMENT_SPEC_SCHEMA_VERSION for spec in report.specs)
    assert all(spec.claim_id for spec in report.specs)
    assert all(spec.scope.population == "msmes" for spec in report.specs)
    assert all(
        spec.scope.geography in {"state_or_region", "displacement_affected"}
        for spec in report.specs
    )
    assert all(spec.scope.time == "annual" for spec in report.specs)
    assert all(spec.recency_horizon == "P90D" for spec in report.specs)
    assert all(spec.lineage_strictness == "strict" for spec in report.specs)
    assert all(spec.quality_minima.min_quality_score >= 0.8 for spec in report.specs)
    assert all(spec.missingness_tolerance <= 0.05 for spec in report.specs)
    assert all(
        {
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
        }
        <= set(spec.mandatory_facets)
        for spec in report.specs
    )


def test_claim_scopes_and_capability_queries_stay_bound_to_linked_facets() -> None:
    resolver = _RecordingCapabilityResolver()
    claims = [
        {
            "claim_id": "claim:component-alpha",
            "claim_family": "implementation",
            "claim_type": "implementation",
            "claim_use": "decision_support",
            "text": "First component outcome.",
            "metadata": {"required_constructs": ["firm_survival"]},
            "facet_refs": ("population:population-a", "geography:area-a", "time:period-a"),
            "concept_spine_refs": ("concept://component-alpha",),
            "authority_profile_refs": ("authority_profile.test",),
        },
        {
            "claim_id": "claim:component-beta",
            "claim_family": "implementation",
            "claim_type": "implementation",
            "claim_use": "decision_support",
            "text": "Second component outcome.",
            "metadata": {"required_constructs": ["firm_survival"]},
            "facet_refs": ("population:population-b", "geography:area-b", "time:period-b"),
            "concept_spine_refs": ("concept://component-beta",),
            "authority_profile_refs": ("authority_profile.test",),
        },
    ]
    facets = (
        {
            "facet_id": "population:population-a",
            "facet_type": "population_predicate",
            "value": "population-a",
        },
        {
            "facet_id": "population:population-b",
            "facet_type": "population_predicate",
            "value": "population-b",
        },
        {"facet_id": "geography:area-b", "facet_type": "geography_predicate", "value": "area-b"},
        {"facet_id": "geography:area-a", "facet_type": "geography_predicate", "value": "area-a"},
        {"facet_id": "time:period-a", "facet_type": "time_predicate", "value": "period-a"},
        {"facet_id": "time:period-b", "facet_type": "time_predicate", "value": "period-b"},
    )
    report = DataRequirementCompiler(
        capability_resolver=resolver,
        scenario_family_construct_rows=(
            {
                "scenario_family": "firm_survival_panel",
                "construct": "firm_survival",
                "producer_ref": "rule://firm-survival/test",
            },
        ),
    ).compile_for_claim_ledger(
        run_id="run-mixed-claim-scopes",
        scenario_id="mixed-claim-scopes",
        claim_ledger={"claims": claims},
        facet_snapshots=facets,
        obligation_graph={"blocking_frontier": []},
    )

    specs = {spec.claim_id: spec for spec in report.specs}
    assert set(specs) == {"claim:component-alpha", "claim:component-beta"}
    assert specs["claim:component-alpha"].scope.population == "population-a"
    assert specs["claim:component-alpha"].scope.geography == "area-a"
    assert specs["claim:component-alpha"].scope.time == "period-a"
    assert specs["claim:component-beta"].scope.population == "population-b"
    assert specs["claim:component-beta"].scope.geography == "area-b"
    assert specs["claim:component-beta"].scope.time == "period-b"
    assert (
        specs["claim:component-alpha"].requirement_id
        != specs["claim:component-beta"].requirement_id
    )
    assert specs["claim:component-alpha"].facet_refs == (
        "population:population-a",
        "geography:area-a",
        "time:period-a",
    )
    assert specs["claim:component-beta"].facet_refs == (
        "population:population-b",
        "geography:area-b",
        "time:period-b",
    )
    assert len(resolver.queries) == 2
    assert len({query.requirement_id for query in resolver.queries}) == 2
    query_by_population = {query.population_filter["type"]: query for query in resolver.queries}
    assert query_by_population["population-a"].geography == "area-a"
    assert query_by_population["population-b"].geography == "area-b"


def test_scope_retains_geography_and_jurisdiction_with_legacy_query_projection() -> None:
    resolver = _RecordingCapabilityResolver()
    report = DataRequirementCompiler(
        capability_resolver=resolver,
        scenario_family_construct_rows=(
            {
                "scenario_family": "regional_labor_data",
                "construct": "labor.regional_employment",
                "producer_ref": "rule://regional-employment",
            },
        ),
    ).compile_for_claim_ledger(
        run_id="ec01-dual-scope-axes",
        scenario_id="ec01-dual-scope-axes",
        claim_ledger={
            "claims": [
                {
                    "claim_id": "claim:regional-employment",
                    "claim_family": "implementation",
                    "claim_type": "implementation",
                    "claim_use": "decision_support",
                    "text": "Employment claim for the named region.",
                    "metadata": {"required_constructs": ["labor.regional_employment"]},
                    "facet_refs": ("population:workers", "geography:region-a", "time:2026"),
                    "concept_spine_refs": ("concept://regional-employment",),
                    "authority_profile_refs": ("authority_profile.test",),
                }
            ]
        },
        facet_snapshots=(
            {
                "facet_id": "population:workers",
                "facet_type": "population_predicate",
                "value": "workers",
            },
            {
                "facet_id": "geography:region-a",
                "facet_type": "geography_predicate",
                "value": "region-a",
            },
            {"facet_id": "time:2026", "facet_type": "time_predicate", "value": "2026"},
        ),
        scope_profile=compiler_module._ScenarioScopeProfile(
            profile_id="scope:country-x",
            jurisdiction="country-x",
        ),
    )

    (spec,) = report.specs
    (query,) = resolver.queries
    assert spec.scope.geography == "region-a"
    assert spec.scope.jurisdiction == "country-x"
    # The current resolver query v1 projects the declared jurisdiction into its
    # single geography field. This legacy projection does not prove the two axes
    # denote the same place; the typed spec keeps both source values.
    assert query.geography == "country-x"
    assert query.geography != spec.scope.geography
    assert len(resolver.queries) == 1


def test_unlinked_mixed_claim_scopes_refuse_before_capability_resolution() -> None:
    resolver = _RecordingCapabilityResolver()
    compiler = DataRequirementCompiler(
        capability_resolver=resolver,
        scenario_family_construct_rows=(
            {
                "scenario_family": "firm_survival_panel",
                "construct": "firm_survival",
                "producer_ref": "rule://firm-survival/test",
            },
        ),
    )

    with pytest.raises(compiler_module.ClaimScopeInputError) as raised:
        compiler.compile_for_claim_ledger(
            run_id="run-unlinked-mixed-scopes",
            scenario_id="unlinked-mixed-scopes",
            claim_ledger={
                "claims": [
                    {
                        "claim_id": "claim:unlinked",
                        "claim_family": "implementation",
                        "claim_type": "implementation",
                        "claim_use": "decision_support",
                        "text": "A claim without scope links.",
                        "metadata": {"required_constructs": ["firm_survival"]},
                        "facet_refs": (),
                        "concept_spine_refs": ("concept://unlinked",),
                        "authority_profile_refs": ("authority_profile.test",),
                    }
                ]
            },
            facet_snapshots=(
                {
                    "facet_id": "population:community",
                    "facet_type": "population_predicate",
                    "value": "community",
                },
                {
                    "facet_id": "population:enterprises",
                    "facet_type": "population_predicate",
                    "value": "enterprises",
                },
            ),
            obligation_graph={"blocking_frontier": []},
        )

    assert raised.value.code == "claim_scope_input_invalid"
    assert raised.value.reason_code == "scope_axis_ambiguous"
    assert isinstance(raised.value, compiler_module.ScenarioScopeProfileInputError)
    assert resolver.queries == []


def test_unambiguous_legacy_claim_without_facet_refs_keeps_single_scope() -> None:
    resolver = _RecordingCapabilityResolver()
    report = DataRequirementCompiler(
        capability_resolver=resolver,
        scenario_family_construct_rows=(
            {
                "scenario_family": "firm_survival_panel",
                "construct": "firm_survival",
                "producer_ref": "rule://firm-survival/test",
            },
        ),
    ).compile_for_claim_ledger(
        run_id="run-single-legacy-scope",
        scenario_id="single-legacy-scope",
        claim_ledger={
            "claims": [
                {
                    "claim_id": "claim:legacy-single",
                    "claim_family": "implementation",
                    "claim_type": "implementation",
                    "claim_use": "decision_support",
                    "text": "A legacy single-scope claim.",
                    "metadata": {"required_constructs": ["firm_survival"]},
                    "facet_refs": (),
                    "concept_spine_refs": ("concept://legacy-single",),
                    "authority_profile_refs": ("authority_profile.test",),
                }
            ]
        },
        facet_snapshots=(
            {
                "facet_id": "population:all",
                "facet_type": "population_predicate",
                "value": "enterprises",
            },
            {"facet_id": "geography:all", "facet_type": "geography_predicate", "value": "coast"},
            {"facet_id": "time:all", "facet_type": "time_predicate", "value": "baseline"},
        ),
        obligation_graph={"blocking_frontier": []},
    )

    spec = report.specs[0]
    assert (spec.scope.population, spec.scope.geography, spec.scope.time) == (
        "enterprises",
        "coast",
        "baseline",
    )
    assert len(resolver.queries) == 1
    assert resolver.queries[0].population_filter["type"] == "enterprises"
    assert all(
        {
            "source_family_matches_compiled_requirement",
            "source_contract_active",
            "observation_time_covers_claim_time",
            "lineage_preserves_required_transformations",
            "missingness_within_tolerance",
        }
        <= set(spec.admissibility_predicates)
        for spec in report.specs
    )


@pytest.mark.parametrize(
    ("reverse", "same_instrument_scope"),
    [(False, False), (True, False), (False, True)],
    ids=("declared", "reversed", "same-instrument-and-scope"),
)
def test_compound_component_graph_resolves_claim_queries_without_cross_joining(
    reverse: bool, same_instrument_scope: bool
) -> None:
    from decimal import Decimal

    from polisyos.ir.governance import (
        InterventionSpec,
        PolicySpec,
        ProblemFrame,
        ScheduleSpec,
        SelectorPredicate,
    )
    from polisyos.ir.observation import IdentificationMode

    profile = UniversalAuthorityProfile(
        profile_id="component_compilation",
        authority_type=PolicyLayerLevel.FEDERAL,
        authoritative_for=("compilation_facets",),
    )
    refs = PolicyGrammarConceptSpineRefs(
        concept_spine_ref="concept-spine://ec01-components",
        jurisdiction_spine_ref="jurisdiction-spine://ec01-components",
        canonical_concept_refs=("concept://ec01-components",),
    )
    financing_population = "children" if same_instrument_scope else "msmes"
    financing_geography = "rural" if same_instrument_scope else "national"
    expected_scope = {
        "delivery": ("children", "rural"),
        "financing": (financing_population, financing_geography),
    }
    intent = PolicyGrammarIntent.from_problem_policy(
        intent_id="ec01_component_scope",
        problem_frame=ProblemFrame(
            problem_id="shared_context",
            domain=ProblemDomain.CUSTOM,
            narrative="A separate global housing subsidy for urban renters.",
        ),
        policy_spec=PolicySpec(
            policy_id="ec01_component_scope",
            interventions=[
                InterventionSpec(
                    intervention_id="delivery",
                    kind="service",
                    target=SelectorPredicate(
                        kind="predicate",
                        field="population",
                        operator="==",
                        value="children",
                    ),
                    schedule=ScheduleSpec(start_step=0, duration_steps=12),
                    params={"budget": Decimal("10")},
                    target_population_type="children",
                    target_region_ids=["rural"],
                    identification_mode=IdentificationMode.SEQUENTIAL,
                ),
                InterventionSpec(
                    intervention_id="financing",
                    kind="service" if same_instrument_scope else "credit",
                    target=SelectorPredicate(
                        kind="predicate",
                        field="population",
                        operator="==",
                        value=financing_population,
                    ),
                    schedule=ScheduleSpec(start_step=0, duration_steps=12),
                    params={"budget": Decimal("10")},
                    target_population_type=financing_population,
                    target_region_ids=[financing_geography],
                    identification_mode=IdentificationMode.BOUNDS_ONLY,
                ),
            ],
        ),
    )
    if reverse:
        assert intent.policy_spec is not None and intent.problem_frame is not None
        reversed_policy = intent.policy_spec.model_copy(
            update={"interventions": list(reversed(intent.policy_spec.interventions))}
        )
        intent = PolicyGrammarIntent.from_problem_policy(
            intent_id=intent.intent_id,
            problem_frame=intent.problem_frame,
            policy_spec=reversed_policy,
        )
    basis = DataRequirementCompiler().compile_obligation_basis(
        intent=intent,
        authority_profile=profile,
        concept_spine_refs=refs,
        run_id="ec01_component_scope",
        generated_at=NOW,
        intent_text="A compound public policy design.",
    )

    assert basis.case.status == "compiled"
    assert basis.case.facets is None
    assert {component.component_id for component in basis.case.components} == {
        "delivery",
        "financing",
    }
    assert basis.facets is not None
    assert basis.obligation_graph is not None
    component_constructs: dict[str, set[str]] = {"delivery": set(), "financing": set()}
    for item in basis.obligation_graph.candidate_frontier:
        component_id = item.metadata.get("component_id")
        if component_id in component_constructs:
            component_constructs[component_id].update(
                construct.removeprefix("construct:")
                for construct in item.metadata.get("required_evidence_constructs", ())
            )
    assert all(component_constructs.values())
    component_rows = {
        component_id: tuple(
            row for row in basis.facets if row["metadata"].get("component_id") == component_id
        )
        for component_id in component_constructs
    }
    assert all(
        {row["facet_type"] for row in rows}
        >= {"population_predicate", "geography_predicate", "time_predicate"}
        for rows in component_rows.values()
    )
    outcome_claims = []
    for component_id, rows in component_rows.items():
        (outcome_row,) = tuple(row for row in rows if row["facet_type"] == "outcome_channel")
        outcome_claims.append(
            {
                "claim_id": f"claim:{component_id}",
                "claim_family": "causal",
                "claim_type": "causal",
                "claim_use": "decision_support",
                "text": f"Causal outcome for component {component_id}.",
                "metadata": {
                    "required_constructs": [
                        "component_shared_signal",
                        "component_shared_signal_two",
                    ]
                },
                "facet_refs": (outcome_row["facet_id"],),
                "concept_spine_refs": (outcome_row["concept_ref"],),
                "authority_profile_refs": (profile.profile_id,),
            }
        )

    construct_families = {}
    for component_id, constructs in component_constructs.items():
        for construct in sorted(constructs):
            construct_families.setdefault(construct, f"{component_id}_{construct}")
    scenario_rows = [
        {
            "scenario_family": family,
            "construct": construct,
            "producer_ref": f"rule://component/{family}",
        }
        for construct, family in construct_families.items()
    ]
    scenario_rows.append(
        {
            "scenario_family": "component_shared_signal",
            "construct": "component_shared_signal",
            "producer_ref": "rule://component/shared-signal",
        }
    )
    scenario_rows.append(
        {
            "scenario_family": "component_shared_signal",
            "construct": "component_shared_signal_two",
            "producer_ref": "rule://component/shared-signal-two",
        }
    )
    resolver = _RecordingCapabilityResolver()
    report = DataRequirementCompiler(
        capability_resolver=resolver,
        scenario_family_construct_rows=scenario_rows,
    ).compile_for_claim_ledger(
        run_id="ec01_component_scope",
        claim_ledger={"claims": outcome_claims},
        facet_snapshots=basis.facets,
        obligation_graph=basis.obligation_graph,
    )

    query_constructs_by_component = {"delivery": set(), "financing": set()}
    shared_signal_query_ids: set[str] = set()
    for query in resolver.queries:
        (component_id,) = tuple(
            key for key in expected_scope if f"claim-{key}" in query.requirement_id
        )
        assert (query.population_filter["type"], query.geography) == expected_scope[component_id]
        query_constructs_by_component[component_id].add(query.construct)
        if query.construct == "component_shared_signal":
            shared_signal_query_ids.add(query.requirement_id)

    assert query_constructs_by_component == {
        component_id: {"component_shared_signal", "component_shared_signal_two"}
        for component_id in component_constructs
    }
    assert len(shared_signal_query_ids) == 2
    specs_by_claim = {claim["claim_id"]: [] for claim in outcome_claims}
    for spec in report.specs:
        specs_by_claim[spec.claim_id].append(spec)
    assert len(specs_by_claim) == 2
    assert basis.obligation_graph.blocking_frontier == ()
    assert report.metadata["obligation_selection"]["source_basis_status"] == "not_established"
    assert report.metadata["obligation_selection"]["unselected_mandatory_ids"] is None
    assert set(report.metadata["candidate_construct_proposals"]) >= set().union(
        *component_constructs.values()
    )
    for component_id, claim in zip(component_constructs, outcome_claims, strict=True):
        expected_families = {"component_shared_signal"}
        specs = specs_by_claim[claim["claim_id"]]
        assert {
            family for spec in specs for family in spec.required_data_families
        } == expected_families
        same_family_specs = [
            spec for spec in specs if spec.required_data_families == ("component_shared_signal",)
        ]
        assert len(same_family_specs) == 2
        assert len({spec.requirement_id for spec in same_family_specs}) == 2
        assert {
            spec.metadata["capability_binding"]["construct_ref"] for spec in same_family_specs
        } == {
            "construct:component_shared_signal",
            "construct:component_shared_signal_two",
        }
        for spec in same_family_specs:
            binding = spec.metadata["capability_binding"]
            resolutions = [
                row
                for row in report.capability_requirement_resolutions
                if row.query.requirement_id == binding["requirement_id"]
            ]
            assert len(resolutions) == 1
            assert resolutions[0].query.construct == binding["construct_ref"].removeprefix(
                "construct:"
            )
        assert all(
            (spec.scope.population, spec.scope.geography) == expected_scope[component_id]
            for spec in specs
        )
        assert all(spec.scope.time == "annual" for spec in specs)
        refs_by_role = {row["facet_type"]: row["facet_id"] for row in component_rows[component_id]}
        expected_scope_refs = tuple(
            refs_by_role[role]
            for role in (
                "outcome_channel",
                "population_predicate",
                "geography_predicate",
                "time_predicate",
            )
        )
        assert all(spec.facet_refs == expected_scope_refs for spec in specs)
        assert all(spec.obligation_refs == () for spec in specs)

    # The N7 family-level compatibility projection may fold equivalent source
    # families, but it must retain every compiled requirement identity.
    from polisyos.runtime.quality.production_data_contract_index import (
        _requirements_from_data_requirement_specs,
    )

    projected = _requirements_from_data_requirement_specs(report.specs)
    shared_projection = tuple(
        row for row in projected if row["expected_family"] == "component_shared_signal"
    )
    shared_spec_ids = {
        spec.requirement_id
        for spec in report.specs
        if spec.required_data_families == ("component_shared_signal",)
    }
    assert len(shared_projection) == 1
    assert set(shared_projection[0]["data_requirement_ids"]) == shared_spec_ids

    reordered_candidate_graph = basis.obligation_graph.model_copy(
        update={"candidate_frontier": tuple(reversed(basis.obligation_graph.candidate_frontier))}
    )
    candidate_baseline = DataRequirementCompiler(
        capability_resolver=_RecordingCapabilityResolver(),
        scenario_family_construct_rows=scenario_rows,
    ).compile_for_claim_ledger(
        run_id="ec01_component_scope",
        claim_ledger={"claims": [outcome_claims[0]]},
        facet_snapshots=basis.facets,
        obligation_graph=basis.obligation_graph,
    )
    surviving = DataRequirementCompiler(
        capability_resolver=_RecordingCapabilityResolver(),
        scenario_family_construct_rows=scenario_rows,
    ).compile_for_claim_ledger(
        run_id="ec01_component_scope",
        claim_ledger={"claims": [outcome_claims[0]]},
        facet_snapshots=basis.facets,
        obligation_graph=reordered_candidate_graph,
    )
    assert surviving.specs == candidate_baseline.specs
    assert surviving.input_content_hash != candidate_baseline.input_content_hash

    ambiguous_claim = {
        **outcome_claims[0],
        "claim_id": "claim:ambiguous-components",
        "facet_refs": tuple(
            next(row["facet_id"] for row in rows if row["facet_type"] == "outcome_channel")
            for rows in component_rows.values()
        ),
    }
    refusing_resolver = _RecordingCapabilityResolver()
    with pytest.raises(compiler_module.ClaimScopeInputError) as raised:
        DataRequirementCompiler(
            capability_resolver=refusing_resolver,
            scenario_family_construct_rows=scenario_rows,
        ).compile_for_claim_ledger(
            run_id="ec01_component_scope_ambiguous",
            claim_ledger={"claims": [ambiguous_claim]},
            facet_snapshots=basis.facets,
            obligation_graph=basis.obligation_graph,
        )
    assert raised.value.reason_code == "claim_spans_multiple_components"
    assert refusing_resolver.queries == []

    component_frontier = next(
        item
        for item in basis.obligation_graph.candidate_frontier
        if item.metadata.get("component_id")
    )
    malformed_frontier = component_frontier.model_copy(
        update={
            "metadata": {
                key: value
                for key, value in component_frontier.metadata.items()
                if key != "component_facet_refs"
            }
        }
    )
    malformed_graph = basis.obligation_graph.model_copy(
        update={
            "bundle_ledger": tuple(
                malformed_frontier if item.bundle_id == component_frontier.bundle_id else item
                for item in basis.obligation_graph.bundle_ledger
            ),
            "candidate_frontier": tuple(
                malformed_frontier if item is component_frontier else item
                for item in basis.obligation_graph.candidate_frontier
            ),
        }
    )
    removed_lineage_resolver = _RecordingCapabilityResolver()
    with pytest.raises(compiler_module.ClaimScopeInputError) as lineage_raised:
        DataRequirementCompiler(
            capability_resolver=removed_lineage_resolver,
            scenario_family_construct_rows=scenario_rows,
        ).compile_for_claim_ledger(
            run_id="ec01_component_scope_lineage_removed",
            claim_ledger={"claims": outcome_claims},
            facet_snapshots=basis.facets,
            obligation_graph=malformed_graph,
        )
    assert lineage_raised.value.reason_code == "component_obligation_facet_binding_invalid"
    assert removed_lineage_resolver.queries == []

    # A candidate component cannot authorize an obligation reference for a
    # sibling claim or supply a fallback when that reference is unbound.
    financing_data = tuple(
        item
        for item in basis.obligation_graph.candidate_frontier
        if item.bundle_key.family == "data" and item.bundle_key.component_id == "financing"
    )
    assert financing_data
    fallback_graph = basis.obligation_graph
    for foreign_ref in (financing_data[0].bundle_id, "outside:obligation"):
        fallback_resolver = _RecordingCapabilityResolver()
        with pytest.raises(compiler_module.ClaimScopeInputError) as fallback_raised:
            DataRequirementCompiler(
                capability_resolver=fallback_resolver,
                scenario_family_construct_rows=scenario_rows,
            ).compile_for_claim_ledger(
                run_id="ec01_component_scope_foreign_obligation",
                claim_ledger={
                    "claims": [
                        {**outcome_claims[0], "obligation_refs": (foreign_ref,)},
                        outcome_claims[1],
                    ]
                },
                facet_snapshots=basis.facets,
                obligation_graph=fallback_graph,
            )
        assert (
            fallback_raised.value.reason_code
            == "claim_obligation_reference_outside_component_scope"
        )
        assert fallback_resolver.queries == []

    conflicting_profile_resolver = _RecordingCapabilityResolver()
    with pytest.raises(compiler_module.ClaimScopeInputError) as profile_raised:
        DataRequirementCompiler(
            capability_resolver=conflicting_profile_resolver,
            scenario_family_construct_rows=scenario_rows,
        ).compile_for_claim_ledger(
            run_id="ec01_component_scope_profile_conflict",
            claim_ledger={"claims": [outcome_claims[0]]},
            facet_snapshots=basis.facets,
            obligation_graph=basis.obligation_graph,
            scope_profile=compiler_module._ScenarioScopeProfile(
                profile_id="scope:wrong-population",
                population="msmes",
            ),
        )
    assert profile_raised.value.reason_code == "scope_profile_population_conflicts_with_facets"
    assert conflicting_profile_resolver.queries == []


def test_scenario_with_candidate_obligations_does_not_compile_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A caller-selected grammar layer does not independently verify the W6.C source.
    source_ledgers = []
    original_compile_claim_decomposition = compiler_module._compile_claim_decomposition

    def capture_source_ledger(payload: dict[str, Any]) -> Any:
        ledger = original_compile_claim_decomposition(payload)
        source_ledgers.append(ledger)
        return ledger

    monkeypatch.setattr(
        compiler_module,
        "_compile_claim_decomposition",
        capture_source_ledger,
    )
    report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": "ec01-source-context",
            "domain": "fiscal",
            "text": (
                "Create a concessional credit guarantee programme for displaced MSMEs in "
                "northern regions in 2026, funded by budget appropriation and delivered "
                "through partner banks to preserve employment."
            ),
            "context": {"authority_type": "organizational"},
        }
    )

    assert report.scenario_id == "ec01-source-context"
    assert report.metadata["scenario_authority_resolution"]["authority_type"] == "organizational"
    assert source_ledgers == []
    assert report.specs == ()
    selection = report.metadata["obligation_selection"]
    assert selection["source_basis_status"] == "not_established"
    assert selection["unselected_mandatory_ids"] is None
    assert selection["candidate_frontier_count"] > 0
    assert "obligation_facet_source_not_established" in selection["issues"]


def test_scenario_without_authority_keeps_grammar_unestablished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_ledgers = []
    original_compile_claim_decomposition = compiler_module._compile_claim_decomposition

    def capture_source_ledger(payload: dict[str, Any]) -> Any:
        ledger = original_compile_claim_decomposition(payload)
        source_ledgers.append(ledger)
        return ledger

    monkeypatch.setattr(
        compiler_module,
        "_compile_claim_decomposition",
        capture_source_ledger,
    )
    report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": "ec01-source-context",
            "domain": "fiscal",
            "text": (
                "At a national level in Ukraine, create a concessional credit guarantee "
                "programme for displaced MSMEs in northern regions."
            ),
            "context": {"country": "Ukraine"},
            "expected_evidence_contract": {
                "admissible_data_source_families": ["credit_program_registry"],
            },
        }
    )

    assert report.scenario_id == "ec01-source-context"
    assert source_ledgers == []
    assert report.metadata["grammar_facets_status"] == "not_established"
    assert report.metadata["scenario_authority_resolution"]["authority_type"] is None
    assert report.metadata["scenario_authority_resolution"]["status"] == "not_established"
    assert (
        report.metadata["scenario_authority_resolution"]["reason_code"]
        == "scenario_authority_type_not_supplied"
    )
    assert report.requirement_basis.basis_grade == "consumer_asserted"
    assert "credit_program_registry" in report.legacy_admissible_data_source_families


def test_missing_authority_preserves_only_explicit_family_as_candidate() -> None:
    scenario = {
        "scenario_id": "ukraine_msme_wartime_credit_support",
        "request": (
            "Create a concessional credit guarantee programme for displaced MSMEs in "
            "northern regions in 2026, funded by budget appropriation and delivered "
            "through partner banks to preserve employment."
        ),
        "domain_hint": "Fiscal support",
        "context": {
            "country": "Ukraine",
            "policy_domain": "wartime_msme_support",
            "query_outcome": "msme_survival_rate",
            "query_treatment": "wartime_credit_support",
            "target_population": "msme",
        },
        "expected_evidence_contract": {
            "admissible_data_source_families": ["datasets"],
            "normative_fact_classes": ["wartime_business_support_authority"],
            "foundry_method_expectations": ["causal_effect_estimation"],
            "conflict_checks": ["eligibility_mismatch"],
            "unacceptable_recommendations": ["recommendation_without_budget_guardrail"],
        },
    }

    report = DataRequirementCompiler(capability_resolver=_fake_resolver()).compile_for_scenario(
        scenario
    )

    assert set(report.legacy_admissible_data_source_families) == {"datasets"}
    assert report.requirement_basis.source == "explicit_scenario_family_declaration"
    assert report.requirement_basis.basis_grade == "consumer_asserted"
    assert (
        "explicit_scenario_family_declaration_candidate_only"
        in report.requirement_basis.reason_codes
    )
    assert report.metadata["grammar_facets_status"] == "not_established"
    assert report.metadata["family_declaration"] == "declared"
    assert report.metadata["scenario_authority_resolution"]["authority_type"] is None
    assert report.metadata["scenario_authority_resolution"]["reason_code"] == (
        "scenario_authority_type_not_supplied"
    )
    assert "production_msme_panel" not in report.legacy_admissible_data_source_families
    assert "regional_displacement_indicators" not in report.legacy_admissible_data_source_families


def test_candidate_need_profile_scopes_compiler_requirement_identity() -> None:
    """Candidate occurrence IDs bind each exact scope while legacy IDs stay stable."""

    from polisyos.fabric import project_data_requirement_to_catalog_needs

    def profile(
        *,
        need_id: str,
        geography: str,
        start: str,
        end: str,
        measurement_unit: str,
        period_basis: str = "calendar_year",
    ) -> dict[str, Any]:
        return {
            "profile_id": f"candidate_acquisition_intent_case_{need_id}",
            "jurisdiction": geography,
            "population": "national economy",
            "time_window": {"start": start, "end": end},
            "time_role": "observation_time",
            "granularity": "annual",
            "required_constructs": ["economic.gdp"],
            "candidate_construct_proposals": [],
            "candidate_occurrence": {
                "schema_version": "policyos.data_requirement.candidate_scope_occurrence.v1",
                "need_id": need_id,
                "measurement_unit": measurement_unit,
                "period_basis": period_basis,
            },
        }

    def compile(candidate_profile: dict[str, Any] | None) -> DataRequirementSpec:
        scenario: dict[str, Any] = {
            "scenario_id": "f1-candidate-occurrence",
            "domain": "fiscal",
            "text": "Measure economic.gdp for the stated national economy.",
            "expected_evidence_contract": {"admissible_data_source_families": ["economic.gdp"]},
        }
        if candidate_profile is not None:
            scenario["scenario_profile"] = candidate_profile
        report = DataRequirementCompiler().compile_for_scenario(scenario)
        matches = tuple(
            spec for spec in report.specs if spec.required_data_families == ("economic.gdp",)
        )
        assert len(matches) == 1
        return matches[0]

    ua_profile = profile(
        need_id="ua_gdp",
        geography="UA",
        start="2024",
        end="2026",
        measurement_unit="percent",
    )
    ca_profile = profile(
        need_id="ca_gdp",
        geography="CA",
        start="2020",
        end="2022",
        measurement_unit="usd",
    )
    ua_spec = compile(ua_profile)
    ca_spec = compile(ca_profile)
    assert ua_spec.requirement_id != ca_spec.requirement_id
    ua_occurrence = ua_spec.metadata["scope_profile"]["candidate_occurrence"]
    ca_occurrence = ca_spec.metadata["scope_profile"]["candidate_occurrence"]
    assert ua_occurrence["need_id"] == "ua_gdp"
    assert ca_occurrence["need_id"] == "ca_gdp"
    assert ua_occurrence["scope_content_sha256"] != ca_occurrence["scope_content_sha256"]

    projected = []
    for spec in (ua_spec, ca_spec):
        needs, projection = project_data_requirement_to_catalog_needs(
            compiled_requirement_spec=spec.model_dump(mode="json")
        )
        assert len(needs) == 1
        assert needs[0].metric == "economic.gdp"
        assert projection["disposition"] == "candidate_only"
        assert (
            "compiled_requirement_fields_not_enforced_by_catalog_query" in projection["limitations"]
        )
        projected.append(needs[0].model_dump(mode="json"))
    assert projected[0]["metric"] == projected[1]["metric"]
    assert projected[0]["geography"] == "UA"
    assert projected[1]["geography"] == "CA"
    assert projected[0]["time_start"] == "2024"
    assert projected[1]["time_start"] == "2020"

    persisted_profile = dict(ua_spec.metadata["scope_profile"])
    persisted_profile["jurisdiction"] = "CA"
    with pytest.raises(ValueError, match="candidate_occurrence_scope_digest_mismatch"):
        compile(persisted_profile)

    legacy_first = compile(None)
    legacy_second = compile(None)
    assert legacy_first.requirement_id == legacy_second.requirement_id
    assert "candidate_occurrence" not in legacy_first.metadata.get("scope_profile", {})

    def compiler_input_hash(candidate_profile: dict[str, Any] | None) -> str:
        parsed_profile = (
            compiler_module._parse_scenario_scope_profile(
                candidate_profile,
                source="candidate_scope_hash_test",
            )
            if candidate_profile is not None
            else None
        )
        report = DataRequirementCompiler().compile_for_claim_ledger(
            run_id="run-f1-candidate-occurrence-hash",
            scenario_id="f1-candidate-occurrence-hash",
            claim_ledger={"claims": []},
            facet_snapshots=(),
            scope_profile=parsed_profile,
        )
        return report.input_content_hash

    same_scope = profile(
        need_id="ua_gdp",
        geography="UA",
        start="2024",
        end="2026",
        measurement_unit="usd",
    )
    changed_unit = profile(
        need_id="ua_gdp",
        geography="UA",
        start="2024",
        end="2026",
        measurement_unit="percent",
    )
    changed_basis = profile(
        need_id="ua_gdp",
        geography="UA",
        start="2024",
        end="2026",
        measurement_unit="usd",
        period_basis="fiscal_year",
    )
    same_scope_hash = compiler_input_hash(same_scope)
    assert same_scope_hash != compiler_input_hash(changed_unit)
    assert same_scope_hash != compiler_input_hash(changed_basis)
    assert compiler_input_hash(None) == compiler_input_hash(None)


def test_missing_resolver_does_not_load_runtime_fixture_when_fallback_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case, facets, _graph, claim_ledger = _compiled_msme_credit_case()

    report = DataRequirementCompiler().compile_for_claim_ledger(
        run_id="run-msme-credit",
        scenario_id="ukraine_msme_wartime_credit_support",
        claim_ledger=claim_ledger,
        facet_snapshots=facets,
        obligation_graph={"blocking_frontier": []},
        authority_profile_refs=(case.authority_profile.profile_id,),
    )

    assert report.specs == ()
    assert report.metadata["capability_index_refs"] == ()


def test_compile_claim_ledger_uses_injected_release_backed_resolver() -> None:
    resolver = _fake_resolver(capability_index_ref="capability-index:release-duckdb-fixture")
    case, facets, graph, claim_ledger = _compiled_msme_credit_case()

    report = DataRequirementCompiler(
        capability_resolver=resolver,
        require_capability_index=True,
    ).compile_for_claim_ledger(
        run_id="run-msme-credit",
        scenario_id="ukraine_msme_wartime_credit_support",
        claim_ledger=claim_ledger,
        facet_snapshots=facets,
        obligation_graph=graph,
        authority_profile_refs=(case.authority_profile.profile_id,),
    )

    binding_refs = {
        spec.metadata.get("capability_binding", {}).get("capability_index_ref")
        for spec in report.specs
    }
    assert binding_refs == {"capability-index:release-duckdb-fixture"}
    assert report.metadata["capability_index_refs"] == ("capability-index:release-duckdb-fixture",)


def test_compile_claim_ledger_requires_injected_resolver_when_configured() -> None:
    case, facets, graph, claim_ledger = _compiled_msme_credit_case()

    with pytest.raises(FileNotFoundError, match="capability resolver"):
        DataRequirementCompiler(require_capability_index=True).compile_for_claim_ledger(
            run_id="run-msme-credit",
            scenario_id="ukraine_msme_wartime_credit_support",
            claim_ledger=claim_ledger,
            facet_snapshots=facets,
            obligation_graph=graph,
            authority_profile_refs=(case.authority_profile.profile_id,),
        )


@pytest.mark.parametrize(
    ("surface", "alias"),
    [
        ("top", "scenario_profile"),
        ("top", "pilot_profile"),
        ("top", "scope_profile"),
        ("top", "profile"),
        ("context", "scenario_profile"),
        ("context", "pilot_profile"),
        ("context", "scope_profile"),
    ],
)
def test_scenario_profile_aliases_preserve_declared_unresolved_identity(
    surface: str,
    alias: str,
) -> None:
    profile = {"profile_ref": "future:ua:2026", "jurisdiction": "UA"}
    scenario = {alias: profile} if surface == "top" else {"context": {alias: profile}}

    parsed = compiler_module._scenario_scope_profile(scenario)

    assert parsed is not None
    assert parsed.profile_id == "future:ua:2026"
    assert parsed.jurisdiction == "UA"


@pytest.mark.parametrize(
    "scenario",
    [
        {"scenario_profile": {}},
        {"scenario_profile": {"profile_id": "  "}},
        {"scenario_profile": {"profile_id": 17}},
        {"scenario_profile": "future:profile"},
        {"scenario_profile": {"profile_id": "future:a", "id": "future:b"}},
        {"scenario_profile": {"profile_id": "future:a", "time_window": []}},
        {"scenario_profile": {"profile_id": "future:a", "scope": "UA"}},
        {"context": {"scope_profile": None}},
        {
            "scenario_profile": {"profile_id": "future:a"},
            "context": {"scope_profile": {"profile_id": "future:b"}},
        },
        {
            "scenario_profile": {
                "profile_id": "future:a",
                "jurisdiction": "UA",
                "scope": {"jurisdiction": "PL"},
            }
        },
        {
            "scenario_profile": {
                "profile_id": "future:a",
                "required_constructs": ["firm_survival"],
                "declared_constructs": ["credit_program_enrollment"],
            }
        },
    ],
)
def test_malformed_or_conflicting_supplied_profile_is_typed_refused(
    scenario: dict[str, object],
) -> None:
    with pytest.raises(compiler_module.ScenarioScopeProfileInputError) as raised:
        DataRequirementCompiler(capability_resolver=_fake_resolver()).compile_for_scenario(
            {
                "scenario_id": "profile_case",
                "request": "Create a credit support programme for MSMEs.",
                "domain_hint": "Fiscal support",
                **scenario,
            }
        )

    assert raised.value.code == "scenario_scope_profile_invalid"
    assert raised.value.reason_code
    assert raised.value.field_path


def test_named_unresolved_profile_binds_requirements_without_promoting_proposals() -> None:
    resolver = _RecordingCapabilityResolver()
    scenario = {
        "scenario_id": "ukraine_msme_wartime_credit_support",
        "request": (
            "Create a concessional credit guarantee programme for displaced MSMEs in "
            "northern regions in 2026, funded by budget appropriation and delivered "
            "through partner banks to preserve employment."
        ),
        "domain_hint": "Fiscal support",
        "context": {
            "country": "Ukraine",
            "policy_domain": "wartime_msme_support",
            "query_outcome": "msme_survival_rate",
            "query_treatment": "wartime_credit_support",
            "target_population": "msme",
        },
        "expected_evidence_contract": {
            "admissible_data_source_families": ["datasets"],
        },
        "scenario_profile": {
            "profile_id": "future:ua:2026",
            "jurisdiction": "UA",
            "time_window": {"start": "2026-01-01", "end": "2026-12-31"},
            "required_constructs": [
                "firm_survival",
                "credit_program_enrollment",
                "scope_only_unique_probe",
            ],
            "candidate_construct_proposals": ["candidate_only_future_construct"],
        },
    }

    report = DataRequirementCompiler(capability_resolver=resolver).compile_for_scenario(scenario)

    assert report.specs
    assert report.requirement_basis.state == "established"
    assert report.requirement_basis.source == "explicit_scenario_family_declaration"
    assert report.requirement_basis.basis_grade == "consumer_asserted"
    queried_constructs = {query.construct for query in resolver.queries}
    assert {
        "firm_survival",
        "credit_program_enrollment",
        "scope_only_unique_probe",
    } <= queried_constructs
    assert "candidate_only_future_construct" not in queried_constructs
    admitted_profile = compiler_module._scenario_scope_profile(scenario)
    assert admitted_profile is not None
    resolution_inputs = compiler_module._construct_resolution_inputs(
        facets=(),
        claims=(),
        obligation_graph=None,
        scenario_id=scenario["scenario_id"],
        declared_constructs=admitted_profile.required_constructs,
        candidate_construct_proposals=admitted_profile.candidate_construct_proposals,
    )
    assert resolution_inputs.required_constructs == (
        "firm_survival",
        "credit_program_enrollment",
        "scope_only_unique_probe",
    )
    assert resolution_inputs.candidate_construct_proposals == ("candidate_only_future_construct",)
    assert all(query.geography == "UA" for query in resolver.queries)
    assert all(query.time_window.start == "2026-01-01" for query in resolver.queries)
    assert all(query.time_window.end == "2026-12-31" for query in resolver.queries)
    assert all(spec.scope.jurisdiction == "UA" for spec in report.specs)
    assert all(
        spec.metadata["scope_profile"]["profile_id"] == "future:ua:2026" for spec in report.specs
    )
    assert all(
        spec.metadata["scope_profile"]["required_constructs"]
        == ["firm_survival", "credit_program_enrollment", "scope_only_unique_probe"]
        for spec in report.specs
    )
    assert all(
        spec.metadata["scope_profile"]["candidate_construct_proposals"]
        == ["candidate_only_future_construct"]
        for spec in report.specs
    )
    assert "candidate_only_future_construct" in report.metadata["candidate_construct_proposals"]
    assert report.capability_resolution_schema_version == (
        "policyos.data_requirement.capability_requirement_resolution.v1"
    )
    resolutions = report.capability_requirement_resolutions
    assert resolutions is not None
    by_construct = {row.query.construct: row for row in resolutions}
    assert set(by_construct) == queried_constructs
    unique = by_construct["scope_only_unique_probe"]
    assert unique.scope_profile_id == "future:ua:2026"
    assert unique.state == "binding_returned"
    assert unique.binding is not None
    assert unique.binding.requirement_id == unique.query.requirement_id
    assert unique.binding.construct_ref == "construct:scope_only_unique_probe"
    assert unique.binding.status == "selected_derived"
    assert unique.binding.capability_index_ref == "capability-index:recording"
    tampered = unique.model_dump(mode="json")
    tampered["binding"]["requirement_id"] = "data-requirement:other:construct"
    from polisyos.data_requirement import CapabilityRequirementResolution

    with pytest.raises(ValidationError, match="capability_resolution_requirement_id_mismatch"):
        CapabilityRequirementResolution.model_validate(tampered)
    assert "candidate_only_future_construct" not in by_construct
    assert tuple(row.query for row in resolutions) == tuple(resolver.queries)
    # With no selected authority layer, the cross-layer semantic intersection
    # may be empty. The caller's proposal remains visible without becoming a
    # resolver query or an admissible family.
    candidate_semantics = report.metadata["candidate_only_semantic_constructs"]
    assert candidate_semantics["status"] in {"candidate_only", "not_established"}
    assert "candidate_only_future_construct" in report.metadata["candidate_construct_proposals"]
    assert "candidate_only_future_construct" not in queried_constructs
    assert "candidate_only_future_construct" not in report.legacy_admissible_data_source_families
    from polisyos.runtime.quality.acquisition_planner import requirement_gaps_from_compiled_specs

    routed_gaps = requirement_gaps_from_compiled_specs(
        data_requirement_specs=report.specs,
        capability_requirement_resolutions=resolutions,
    )
    for resolution in resolutions:
        if resolution.query.source_family_alias:
            assert any(
                resolution in (gap.capability_requirement_resolutions or ())
                for gap in routed_gaps
                if resolution.query.source_family_alias in gap.scenario_requirement_refs
            )
    round_trip = type(report).model_validate(report.model_dump(mode="json"))
    assert round_trip.capability_requirement_resolutions == resolutions
    assert (
        data_requirement_compilation_audit_surface(report)["capability_requirement_resolutions"]
        == report.model_dump(mode="json")["capability_requirement_resolutions"]
    )
    blocked = by_construct["credit_program_enrollment"]
    assert blocked.binding is not None
    assert blocked.binding.status == "blocked_acquisition_required"
    assert blocked.binding.blocked_reasons == ("acquisition_required",)
    assert any(
        blocked in (gap.capability_requirement_resolutions or ())
        for gap in routed_gaps
        if "credit_program_registry" in gap.scenario_requirement_refs
    )


def test_governed_resolver_basis_is_recomputed_from_mapped_construct_inputs() -> None:
    report = DataRequirementCompiler(
        capability_resolver=_fake_resolver(),
        scenario_family_construct_rows=(
            {
                "scenario_family": "production_msme_panel",
                "construct": "firm_survival",
                "producer_ref": "rule://scenario-family/firm-survival",
            },
        ),
    ).compile_for_claim_ledger(
        run_id="run-governed-basis",
        scenario_id="governed-basis-case",
        claim_ledger={
            "claims": [
                {
                    "claim_id": "claim:firm-survival",
                    "claim_family": "implementation",
                    "claim_type": "implementation",
                    "claim_use": "decision_support",
                    "text": "Business continuity outcome.",
                    "metadata": {"required_constructs": ["firm_survival"]},
                    "facet_refs": [],
                    "authority_profile_refs": ["authority_profile.test"],
                    "concept_spine_refs": ["concept://business-continuity"],
                }
            ]
        },
        facet_snapshots=(),
        obligation_graph={"blocking_frontier": []},
        authority_profile_refs=("authority_profile.test",),
    )

    assert report.requirement_basis.state == "established"
    assert report.requirement_basis.source == "governed_capability_resolution"
    assert report.requirement_basis.basis_grade == "recomputed"
    assert "capability-index:capability-index:test-port" in report.requirement_basis.source_refs
    assert report.producer_report_ref in report.requirement_basis.source_refs
    assert report.subject_refs
    assert report.rule_version_refs
    assert report.input_content_hash.startswith("sha256:")


def test_construct_resolution_inputs_merge_required_sources_without_promoting_proposals() -> None:
    profile_required = ("profile_required", "shared_required")
    resolution_inputs = compiler_module._construct_resolution_inputs(
        facets=({"required_constructs": ["facet_required"]},),
        claims=(
            {
                "claim_id": "claim:requirements",
                "required_constructs": ["claim_required", "profile_required"],
            },
        ),
        obligation_graph={
            "blocking_frontier": [
                {"metadata": {"required_evidence_constructs": ["graph_only_candidate"]}}
            ]
        },
        scenario_id="merged-requirements",
        declared_constructs=profile_required,
        candidate_construct_proposals=("proposal_only",),
    )

    assert resolution_inputs.required_constructs == (
        "profile_required",
        "shared_required",
        "facet_required",
        "claim_required",
    )
    assert set(resolution_inputs.candidate_construct_proposals) == {
        "graph_only_candidate",
        "proposal_only",
    }


def test_opaque_scenario_id_is_not_semantic_input() -> None:
    claim = SimpleNamespace(text="", metadata={})

    constructs = compiler_module._required_constructs_from_semantics(
        facets=(),
        claims=(claim,),
        scenario_id="parent-support",
    )

    assert constructs == ()


def test_negated_topic_does_not_become_required_construct() -> None:
    claim = SimpleNamespace(
        text="No housing or rent intervention is requested.",
        metadata={},
    )

    constructs = compiler_module._required_constructs_from_semantics(
        facets=(),
        claims=(claim,),
        scenario_id="case-alpha",
    )

    assert constructs == ()


def test_generic_scope_does_not_infer_pilot_jurisdiction_or_start() -> None:
    facets = {
        "facet:geography": {
            "facet_type": "geography_predicate",
            "value": "national",
        },
        "facet:time": {
            "facet_type": "time_predicate",
            "value": "annual",
        },
    }

    scope = compiler_module._scope_from_facets(facets)

    assert scope.jurisdiction is None
    assert compiler_module._time_start_for_scope(scope) is None


def test_unverified_obligation_graph_constructs_remain_candidate_proposals() -> None:
    claim = SimpleNamespace(text="housing rent support", metadata={})
    scope = DataRequirementScope(
        population="population",
        geography="geography",
        time="time",
    )

    resolution_inputs = compiler_module._construct_resolution_inputs(
        facets=(),
        claims=(claim,),
        obligation_graph={
            "blocking_frontier": [
                {
                    "metadata": {
                        "required_evidence_constructs": ["firm_survival"],
                    }
                }
            ]
        },
        scenario_id="parent-support",
    )
    assert resolution_inputs.required_constructs == ()
    assert set(resolution_inputs.candidate_construct_proposals) == {
        "firm_survival",
        "housing_rent_burden",
    }

    explicit_resolver = _RecordingCapabilityResolver()
    bindings = compiler_module._capability_bindings_for_requirements(
        facets=(),
        claims=(claim,),
        obligation_graph={
            "blocking_frontier": [
                {
                    "metadata": {
                        "required_evidence_constructs": ["firm_survival"],
                    }
                }
            ]
        },
        scenario_id="parent-support",
        scope=scope,
        resolver=explicit_resolver,
    )
    assert bindings == ()
    assert explicit_resolver.queries == []

    proposal_resolver = _RecordingCapabilityResolver()
    bindings = compiler_module._capability_bindings_for_requirements(
        facets=(),
        claims=(claim,),
        obligation_graph={"blocking_frontier": []},
        scenario_id="case-alpha",
        scope=scope,
        resolver=proposal_resolver,
    )
    assert bindings == ()
    assert proposal_resolver.queries == []


def test_claim_obligation_refs_from_unverified_graph_remain_candidate_metadata() -> None:
    _, facets, graph, _ = _compiled_msme_credit_case()
    claim = {
        "claim_id": "claim:unverified-obligation-ref",
        "claim_family": "causal",
        "claim_type": "causal",
        "claim_use": "decision_support",
        "text": "Synthetic consumer input with a copied obligation reference.",
        "metadata": {"required_constructs": ["firm_survival"]},
        "obligation_refs": ("obl:copied-unverified-reference",),
        "source_attribution": ("synthetic_data_requirement_consumer_fixture",),
    }

    report = DataRequirementCompiler(capability_resolver=_fake_resolver()).compile_for_claim_ledger(
        run_id="run-unverified-obligation-ref",
        claim_ledger={"claims": [claim]},
        facet_snapshots=facets,
        obligation_graph=graph,
    )

    assert report.specs
    assert all(spec.obligation_refs == () for spec in report.specs)
    candidate_refs = report.metadata["candidate_claim_obligation_refs"]
    assert candidate_refs["source_basis_status"] == "not_established"
    assert candidate_refs["claims"] == [
        {
            "claim_id": "claim:unverified-obligation-ref",
            "obligation_refs": ["obl:copied-unverified-reference"],
        }
    ]


def test_semantic_topic_proposal_does_not_cross_capability_authority_boundary() -> None:
    resolver = _RecordingCapabilityResolver()
    claim = SimpleNamespace(text="housing rent support", metadata={})

    bindings = compiler_module._capability_bindings_for_requirements(
        facets=(),
        claims=(claim,),
        obligation_graph=None,
        scenario_id="case-alpha",
        scope=DataRequirementScope(
            population="population",
            geography="geography",
            time="time",
        ),
        resolver=resolver,
    )

    assert bindings == ()
    assert resolver.queries == []


def test_scenario_adapter_accepts_text_request_and_domain_context() -> None:
    scenarios = (
        {
            "scenario_id": "opaque-case",
            "text": "A neutral health policy statement.",
            "domain": "healthcare",
        },
        {
            "scenario_id": "opaque-case-two",
            "request": "A neutral fiscal policy request.",
            "domain_hint": "fiscal",
        },
    )

    adapted = tuple(compiler_module._scenario_adapter_input(row) for row in scenarios)

    assert tuple((item.text, item.domain) for item in adapted) == (
        ("A neutral health policy statement.", ProblemDomain.HEALTHCARE),
        ("A neutral fiscal policy request.", ProblemDomain.FISCAL),
    )
    assert all(item.authority_resolution.authority_type is None for item in adapted)


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ({}, None),
        ({"authority_type": "local"}, None),
        ({"text": "A national program in Ukraine", "context": {"country": "Ukraine"}}, None),
        ({"context": {"authority_type": "Ukraine"}}, None),
        ({"context": {"authority_type": "national"}}, None),
        ({"context": {"authority_type": "oblast"}}, None),
        ({"context": {"authority_type": "LOCAL"}}, None),
        ({"context": {"authority_type": "federal"}}, PolicyLayerLevel.FEDERAL),
        ({"context": {"authority_type": "state"}}, PolicyLayerLevel.STATE),
        ({"context": {"authority_type": "local"}}, PolicyLayerLevel.LOCAL),
        ({"context": {"authority_type": "organizational"}}, PolicyLayerLevel.ORGANIZATIONAL),
        ({"context": {"authority_type": PolicyLayerLevel.STATE}}, PolicyLayerLevel.STATE),
    ],
)
def test_scenario_authority_layer_requires_exact_context_declaration(
    scenario: dict[str, Any],
    expected: PolicyLayerLevel | None,
) -> None:
    assert compiler_module._authority_type_for_scenario(scenario) is expected


@pytest.mark.parametrize(
    ("context", "expected_reason", "expected_raw_value"),
    [
        ({"country": "Ukraine"}, "scenario_authority_type_not_supplied", None),
        (
            {"country": "Ukraine", "authority_type": "oblast"},
            "scenario_authority_type_invalid",
            "oblast",
        ),
    ],
)
def test_missing_or_invalid_authority_uses_candidate_fallback(
    monkeypatch: pytest.MonkeyPatch,
    context: dict[str, object],
    expected_reason: str,
    expected_raw_value: str | None,
) -> None:
    resolver = _RecordingCapabilityResolver()
    scenario_probes: list[tuple[object | None, str | None, str]] = []
    original_compile_scenario = DataRequirementCompiler.compile_for_scenario

    def track_layer_probe(
        self: DataRequirementCompiler, scenario: dict[str, Any]
    ) -> DataRequirementCompilationReport:
        report = original_compile_scenario(self, scenario)
        authority = report.metadata["scenario_authority_resolution"]
        scenario_probes.append(
            (
                self._capability_resolver,
                authority["authority_type"],
                authority["status"],
            )
        )
        return report

    monkeypatch.setattr(DataRequirementCompiler, "compile_for_scenario", track_layer_probe)
    report = DataRequirementCompiler(capability_resolver=resolver).compile_for_scenario(
        {
            "scenario_id": "unresolved-authority-candidate",
            "text": ("At a national level in Ukraine, create a local regional credit programme."),
            "domain": "fiscal",
            "context": context,
            "scope_profile": {
                "profile_id": "scope:declared-candidate",
                "jurisdiction": "UA",
                "required_constructs": ["credit_program_enrollment"],
                "candidate_construct_proposals": ["future_candidate_only"],
            },
            "expected_evidence_contract": {
                "admissible_data_source_families": ["credit_program_registry"],
            },
        }
    )

    assert len(scenario_probes) == len(PolicyLayerLevel) + 1
    assert scenario_probes[:-1] == [(None, layer.value, "resolved") for layer in PolicyLayerLevel]
    assert scenario_probes[-1] == (resolver, None, "not_established")
    authority = report.metadata["scenario_authority_resolution"]
    assert authority["authority_type"] is None
    assert authority["status"] == "not_established"
    assert authority["reason_code"] == expected_reason
    assert authority["raw_value"] == expected_raw_value
    assert authority["rule_version_ref"] in report.rule_version_refs
    assert report.metadata["fallback"] == "candidate_requirements_when_grammar_facets_unavailable"
    assert report.metadata["grammar_facets_status"] == "not_established"
    assert "credit_program_enrollment" in {query.construct for query in resolver.queries}
    assert "future_candidate_only" not in {query.construct for query in resolver.queries}
    assert "future_candidate_only" in report.metadata["candidate_construct_proposals"]
    assert "credit_program_registry" in {
        family for spec in report.specs for family in spec.required_data_families
    }


def test_explicit_authority_type_reaches_grammar_without_country_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_compile = compiler_module.PolicyGrammarCompiler.compile
    captured: list[PolicyLayerLevel] = []

    def capture_compile(
        owner: object,
        *,
        intent: PolicyGrammarIntent,
        authority_profile: UniversalAuthorityProfile,
        concept_spine_refs: PolicyGrammarConceptSpineRefs,
    ) -> Any:
        captured.append(authority_profile.authority_type)
        return original_compile(
            owner,
            intent=intent,
            authority_profile=authority_profile,
            concept_spine_refs=concept_spine_refs,
        )

    monkeypatch.setattr(compiler_module.PolicyGrammarCompiler, "compile", capture_compile)
    report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": "explicit-organizational-layer",
            "text": "A national Ukraine programme with regional delivery.",
            "domain": "fiscal",
            "context": {
                "country": "Ukraine",
                "authority_type": "organizational",
            },
        }
    )

    assert captured == [PolicyLayerLevel.ORGANIZATIONAL]
    resolution = report.metadata["scenario_authority_resolution"]
    assert resolution["authority_type"] == "organizational"
    assert resolution["source"] == "context.authority_type"
    assert resolution["status"] == "resolved"
    assert resolution["reason_code"] == "explicit_context_authority_type"


def test_removed_family_heuristic_stays_removed_when_legacy_flag_marker_is_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Keep the old marker as a falsifier: it must not resurrect heuristic families.
    monkeypatch.setenv("POLISYOS_DATA_REQ_FAMILY_FALLBACK_FROM_HARDCODED", "true")
    claim_ledger = {
        "claims": [
            {
                "claim_id": "claim:legacy-worker",
                "claim_family": "implementation",
                "claim_type": "implementation",
                "claim_use": "decision_support",
                "text": "Worker employment outcomes need a labor-force panel.",
                "facet_refs": ("facet:workers",),
                "authority_profile_refs": ("authority_profile.legacy",),
                "concept_spine_refs": ("concept://legacy/workers",),
            }
        ]
    }
    facets = (
        {
            "facet_id": "facet:workers",
            "facet_type": "population_predicate",
            "value": "workers",
            "concept_ref": "concept://legacy/workers",
            "authority_profile": "authority_profile.legacy",
        },
    )

    report = DataRequirementCompiler().compile_for_claim_ledger(
        run_id="run-legacy-worker",
        scenario_id="legacy_worker_case",
        claim_ledger=claim_ledger,
        facet_snapshots=facets,
        obligation_graph={"blocking_frontier": []},
        authority_profile_refs=("authority_profile.legacy",),
    )

    assert report.specs == ()
    assert report.legacy_admissible_data_source_families == ()
    assert report.requirement_basis.state == "not_established"
    assert report.requirement_basis.reason_codes == ("no_explicit_or_governed_data_basis",)


def test_no_family_is_inferred_from_claim_text_without_explicit_basis() -> None:
    claim_ledger = {
        "claims": [
            {
                "claim_id": "claim:legacy-worker",
                "claim_family": "implementation",
                "claim_type": "implementation",
                "claim_use": "decision_support",
                "text": "Worker employment outcomes need a labor-force panel.",
                "facet_refs": ("facet:workers",),
                "authority_profile_refs": ("authority_profile.legacy",),
                "concept_spine_refs": ("concept://legacy/workers",),
            }
        ]
    }
    facets = (
        {
            "facet_id": "facet:workers",
            "facet_type": "population_predicate",
            "value": "workers",
            "concept_ref": "concept://legacy/workers",
            "authority_profile": "authority_profile.legacy",
        },
    )

    report = DataRequirementCompiler().compile_for_claim_ledger(
        run_id="run-legacy-worker",
        scenario_id="legacy_worker_case",
        claim_ledger=claim_ledger,
        facet_snapshots=facets,
        obligation_graph={"blocking_frontier": []},
        authority_profile_refs=("authority_profile.legacy",),
    )

    assert report.specs == ()
    assert report.legacy_admissible_data_source_families == ()
    assert report.requirement_basis.state == "not_established"


def test_scenario_report_distinguishes_explicit_empty_from_unknown_basis() -> None:
    report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": "empty-data-basis",
            "text": "A neutral public policy statement.",
            "domain": "healthcare",
            "expected_evidence_contract": {"admissible_data_source_families": []},
        }
    )

    assert report.specs == ()
    assert report.requirement_basis.state == "not_established"
    assert report.requirement_basis.source == "explicit_scenario_family_declaration"
    assert report.requirement_basis.basis_grade == "not_established"
    assert "explicit_empty_family_declaration_not_proof" in report.requirement_basis.reason_codes
    assert "empty_compilation_not_proof_of_no_data" in report.requirement_basis.reason_codes
    assert report.producer_report_ref in report.requirement_basis.source_refs
    assert report.input_content_hash.startswith("sha256:")


def test_scenario_family_declaration_remains_candidate_scoped() -> None:
    report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": "declared-family-candidate",
            "text": "A neutral public policy statement.",
            "domain": "healthcare",
            "expected_evidence_contract": {"admissible_data_source_families": ["health_panel"]},
        }
    )

    assert report.requirement_basis.state == "established"
    assert report.requirement_basis.source == "explicit_scenario_family_declaration"
    assert report.requirement_basis.basis_grade == "consumer_asserted"
    assert (
        "explicit_scenario_family_declaration_candidate_only"
        in report.requirement_basis.reason_codes
    )


def test_requirement_spec_rejects_authority_free_or_structural_only_specs() -> None:
    with pytest.raises(ValidationError, match="authority_profile_refs"):
        DataRequirementSpec(
            requirement_id="data-requirement:claim-a",
            claim_id="claim-a",
            required_data_families=("production_msme_panel",),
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
            admissibility_predicates=("source_family_matches_compiled_requirement",),
            mandatory_facets=("source_contract_ref",),
            facet_refs=("facet:instrument",),
            obligation_refs=("obl:data",),
            concept_spine_refs=("concept:msme",),
            authority_profile_refs=(),
        )


def test_compilation_report_is_persisted_as_replayable_artifact(tmp_path) -> None:
    case, facets, graph, claim_ledger = _compiled_msme_credit_case()
    report = DataRequirementCompiler().compile_for_claim_ledger(
        run_id="run-msme-credit",
        scenario_id="ukraine_msme_wartime_credit_support",
        claim_ledger=claim_ledger,
        facet_snapshots=facets,
        obligation_graph=graph,
        authority_profile_refs=(case.authority_profile.profile_id,),
    )

    path = write_data_requirement_compilation_report(report, tmp_path)
    persisted = json.loads(path.read_text(encoding="utf-8"))
    surface = data_requirement_compilation_audit_surface(report)

    assert (
        path.name
        == f"sha256-{hashlib.sha256(path.read_bytes()).hexdigest()}-data-requirements.json"
    )
    assert persisted["schema_version"] == "policyos.data_requirement_compilation.v2"
    assert persisted["producer_report_ref"] == "event://data-requirement/run-msme-credit"
    # This unit fixture uses the compiler without a governed resolver. Legacy
    # construct-to-family rows alone cannot establish the basis.
    assert persisted["requirement_basis"]["state"] == "not_established"
    assert persisted["requirement_basis"]["basis_grade"] == "not_established"
    assert persisted["requirement_basis"]["reason_codes"] == [
        "governed_capability_resolution_incomplete"
    ]
    assert persisted["runtime_event_ref"] == "event://data-requirement/run-msme-credit"
    assert surface["surface"] == "data_requirement.audit_surface"
    assert surface["summary"]["requirement_count"] == len(report.specs)
    assert surface["authority_boundary"]["authoritative_for"] == [
        "data_requirements",
        "fabric_source_selection_preconditions",
        "scenario_evidence_contract_legacy_projection",
    ]


def _writer_identity_report(run_id: str) -> DataRequirementCompilationReport:
    return DataRequirementCompiler().compile_for_claim_ledger(
        run_id=run_id,
        scenario_id="writer-identity-test",
        claim_ledger={"claims": []},
        facet_snapshots=(),
        obligation_graph={"blocking_frontier": []},
    )


def test_v2_report_writer_uses_byte_identity_for_run_id_collisions(tmp_path) -> None:
    run_ids = ("run/a", "run-a", "runA", "runa", "run%a", "café")
    paths = []

    for run_id in run_ids:
        report = _writer_identity_report(run_id)
        path = write_data_requirement_compilation_report(report, tmp_path)
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()

        assert path.name == f"sha256-{digest}-data-requirements.json"
        assert json.loads(raw)["run_id"] == run_id
        paths.append(path)

    assert len(set(paths)) == len(run_ids)


def test_v2_report_writer_reuses_exact_bytes_and_refuses_hash_path_clobber(tmp_path) -> None:
    report = _writer_identity_report("same-run")
    path = write_data_requirement_compilation_report(report, tmp_path)
    original_bytes = path.read_bytes()

    repeated_path = write_data_requirement_compilation_report(report, tmp_path)

    assert repeated_path == path
    assert repeated_path.read_bytes() == original_bytes

    path.write_bytes(b"different existing bytes")
    with pytest.raises(ValueError, match="data_requirement_report_content_conflict"):
        write_data_requirement_compilation_report(report, tmp_path)
    assert path.read_bytes() == b"different existing bytes"


def test_v1_report_writer_preserves_bytes_and_refuses_legacy_name_collision(tmp_path) -> None:
    payload = json.loads(_historical_v1_compiler_report_path().read_bytes())
    payload["run_id"] = "run/a"
    first_bytes = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    first_path = write_data_requirement_compilation_report(first_bytes, tmp_path)
    repeated_path = write_data_requirement_compilation_report(first_bytes, tmp_path)

    assert first_path.name == "run-a-data-requirements.json"
    assert repeated_path == first_path
    assert first_path.read_bytes() == first_bytes

    payload["run_id"] = "run-a"
    collision_bytes = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    with pytest.raises(ValueError, match="data_requirement_report_content_conflict"):
        write_data_requirement_compilation_report(collision_bytes, tmp_path)
    assert first_path.read_bytes() == first_bytes


def test_versioned_report_reader_preserves_tracked_v1_bytes_as_unknown(tmp_path) -> None:
    artifact_path = _historical_v1_compiler_report_path()
    original_bytes = artifact_path.read_bytes()
    payload = json.loads(original_bytes)

    report = parse_data_requirement_compilation_report(original_bytes)

    assert isinstance(report, DataRequirementCompilationReportV1)
    assert report.schema_version == "policyos.data_requirement_compilation.v1"
    assert report.run_id == payload["run_id"]
    assert report.scenario_id == payload["scenario_id"]
    assert report.metadata == payload["metadata"]
    assert hashlib.sha256(original_bytes).hexdigest() == (
        "d1d31eef31ddf6c0781d601be7325144e3f36292142abac20e5dd4413fb481d2"
    )
    assert report.original_bytes == original_bytes
    assert report.model_dump(mode="json", exclude_unset=True) == payload
    assert "requirement_basis" not in report.model_dump(mode="json")

    mapping_surface = data_requirement_compilation_audit_surface(payload)
    mapping_output = write_data_requirement_compilation_report(payload, tmp_path / "mapping")
    assert mapping_surface["schema_version"] == payload["schema_version"]
    assert mapping_surface["run_id"] == payload["run_id"]
    assert mapping_surface["requirement_basis"]["state"] == "not_established"
    assert json.loads(mapping_output.read_text(encoding="utf-8")) == payload

    basis = report.requirement_basis
    assert basis.state == "not_established"
    assert basis.basis_grade == "not_established"
    assert basis.reason_codes == ("legacy_report_basis_not_carried",)
    assert basis.source_refs == ()

    surface = data_requirement_compilation_audit_surface(original_bytes)
    assert surface["schema_version"] == "policyos.data_requirement_compilation.v1"
    assert surface["run_id"] == payload["run_id"]
    assert surface["metadata"] == payload["metadata"]
    assert surface["requirement_basis"] == basis.model_dump(mode="json")

    written_path = write_data_requirement_compilation_report(original_bytes, tmp_path)
    assert written_path.read_bytes() == original_bytes
    assert json.loads(written_path.read_bytes()) == payload


def test_v1_report_reader_rejects_extra_or_forged_basis_fields() -> None:
    legacy = json.loads(_historical_v1_compiler_report_path().read_bytes())
    forged_basis = {
        "schema_version": "policyos.data_requirement_basis_resolution.v1",
        "state": "established",
        "source": "explicit_scenario_family_declaration",
        "basis_grade": "consumer_asserted",
        "reason_codes": ["explicit_scenario_family_declaration_candidate_only"],
        "source_refs": ["scenario:opaque-case-alpha"],
    }

    with pytest.raises(ValidationError):
        parse_data_requirement_compilation_report({**legacy, "unrecognized": "value"})
    with pytest.raises(ValidationError):
        parse_data_requirement_compilation_report({**legacy, "requirement_basis": forged_basis})
    with pytest.raises(ValidationError):
        DataRequirementCompilationReport.model_validate(legacy)


def test_report_reader_rejects_unsupported_or_malformed_versions() -> None:
    legacy = json.loads(_historical_v1_compiler_report_path().read_bytes())

    with pytest.raises(ValueError, match="unsupported_data_requirement_compilation_schema_version"):
        parse_data_requirement_compilation_report(
            {key: value for key, value in legacy.items() if key != "schema_version"}
        )
    with pytest.raises(ValueError, match="unsupported_data_requirement_compilation_schema_version"):
        parse_data_requirement_compilation_report(
            {**legacy, "schema_version": "policyos.data_requirement_compilation.v99"}
        )
    with pytest.raises(ValueError, match="duplicate_data_requirement_report_json_key"):
        parse_data_requirement_compilation_report(
            b'{"schema_version":"policyos.data_requirement_compilation.v1",'
            b'"schema_version":"policyos.data_requirement_compilation.v2"}'
        )

    current_v2 = DataRequirementCompilationReport(run_id="run-current-v2").model_dump(mode="json")
    malformed_basis = {
        **current_v2,
        "requirement_basis": {
            **current_v2["requirement_basis"],
            "forged": "present but not in the v2 contract",
        },
    }
    with pytest.raises(ValidationError):
        parse_data_requirement_compilation_report(malformed_basis)


def _historical_v1_compiler_report_path() -> Path:
    relative_path = Path(
        "docs/research/e02-cloud-test-plan/implementation-handoffs/"
        "A/compiler-full/compiler-readback.json"
    )
    for parent in Path(__file__).resolve().parents:
        candidate = parent / relative_path
        if candidate.is_file():
            return candidate
    raise AssertionError("tracked historical v1 compiler report not found")


def _compiled_msme_credit_case() -> tuple[Any, tuple[dict[str, object], ...], Any, Any]:
    text = (
        "Create a concessional credit guarantee programme for displaced MSMEs in "
        "northern regions in 2026, funded by budget appropriation and delivered "
        "through partner banks to preserve employment."
    )
    case = PolicyGrammarCompiler().compile(
        intent=PolicyGrammarIntent(
            intent_id="intent-msme-credit",
            text=text,
            domain=ProblemDomain.FISCAL,
        ),
        authority_profile=UniversalAuthorityProfile(
            profile_id="authority_profile.msme_governed",
            authority_type=PolicyLayerLevel.LOCAL,
        ),
        concept_spine_refs=PolicyGrammarConceptSpineRefs(
            concept_spine_ref="concept-spine://w7/msme-credit",
            jurisdiction_spine_ref="jurisdiction-spine://ua",
            canonical_concept_refs=("concept://policy/msme-credit",),
        ),
    )
    facets = facet_snapshots_for_obligation_graph(case)
    graph = compile_obligation_graph(
        run_id="run-msme-credit",
        facets=facets,
        governed_rules=build_seed_obligation_rule_catalog().rules,
        generated_at=NOW,
        complexity_budget=ComplexityBudget(max_frontier_items=8),
        intent_text=text,
    )
    # This is an explicit synthetic input for the DataRequirementCompiler
    # consumer tests. The separately supplied W6.C graph is candidate-only and
    # is intentionally not used to manufacture claim obligations.
    scope_facets = tuple(
        facet
        for facet in facets
        if facet["facet_type"]
        in {
            "population_predicate",
            "geography_predicate",
            "time_predicate",
            "instrument_type",
            "delivery_channel",
        }
    )
    claim_ledger = {
        "claims": [
            {
                "claim_id": "claim:synthetic-msme-credit-consumer-fixture",
                "claim_family": "causal",
                "claim_type": "causal",
                "claim_use": "decision_support",
                "text": text,
                "metadata": {
                    "required_constructs": [
                        "firm_survival",
                        "credit_program_enrollment",
                        "regional_displacement_pressure",
                    ],
                    "fixture_source": "explicit_synthetic_data_requirement_consumer_input",
                },
                "facet_refs": tuple(facet["facet_id"] for facet in scope_facets),
                "concept_spine_refs": (case.concept_spine_ref,),
                "authority_profile_refs": (case.authority_profile.profile_id,),
                "source_attribution": ("synthetic_data_requirement_consumer_fixture",),
            }
        ]
    }
    return case, facets, graph, claim_ledger


def test_obligation_basis_compiler_preserves_inputs_and_candidate_status() -> None:
    import polisyos.data_requirement as data_requirement

    assert data_requirement.PolicyGrammarConceptSpineRefs is PolicyGrammarConceptSpineRefs
    assert data_requirement.PolicyGrammarIntent is PolicyGrammarIntent
    assert data_requirement.UniversalAuthorityProfile is UniversalAuthorityProfile

    compiler = DataRequirementCompiler()
    intent = PolicyGrammarIntent(
        intent_id="runtime-constraint-stage",
        text="Create a national concessional credit programme for MSMEs in 2026.",
        domain=ProblemDomain.FISCAL,
    )
    profile = UniversalAuthorityProfile(
        profile_id="runtime-constraint-candidate",
        authority_type=PolicyLayerLevel.FEDERAL,
        source_classification="llm_candidate",
        authoritative_for=("compilation_facets",),
    )
    concept_refs = PolicyGrammarConceptSpineRefs(
        concept_spine_ref="cas://concept-spine/runtime-constraint-stage",
        jurisdiction_spine_ref="cas://jurisdiction/runtime-constraint-stage",
        canonical_concept_refs=("concept://runtime-constraint-stage",),
    )

    candidate = compiler.compile_obligation_basis(
        intent=intent,
        authority_profile=profile,
        concept_spine_refs=concept_refs,
        run_id="runtime-constraint-stage",
        generated_at=NOW,
        intent_text=intent.text,
    )

    assert candidate.case.status == "candidate_unverified"
    assert candidate.case.authority_profile is profile
    assert candidate.case.concept_spine_ref == concept_refs.concept_spine_ref
    assert candidate.facets is None
    assert candidate.rule_catalog is None
    assert candidate.obligation_graph is None

    admitted = compiler.compile_obligation_basis(
        intent=intent,
        authority_profile=UniversalAuthorityProfile(
            profile_id="runtime-constraint-deterministic",
            authority_type=PolicyLayerLevel.LOCAL,
        ),
        concept_spine_refs=concept_refs,
        run_id="runtime-constraint-stage",
        generated_at=NOW,
        intent_text=intent.text,
    )

    assert admitted.case.status == "compiled"
    assert admitted.facets
    assert admitted.rule_catalog is not None
    assert admitted.obligation_graph is not None
    assert admitted.obligation_graph.run_id == "runtime-constraint-stage"
    assert admitted.obligation_graph.generated_at == NOW
    assert admitted.obligation_graph.facets


@pytest.mark.parametrize(
    "level", [PolicyLayerLevel.FEDERAL, PolicyLayerLevel.STATE, PolicyLayerLevel.LOCAL]
)
@pytest.mark.parametrize(
    "scope",
    ["", " in an unknown_region", " for international partners", " with rural and national scope"],
)
def test_missing_scope_never_inherits_authority_jurisdiction(
    level: PolicyLayerLevel, scope: str
) -> None:
    intent = PolicyGrammarIntent(
        intent_id="unscoped-credit",
        text=f"Create a concessional credit programme for MSMEs in 2026{scope}.",
        domain=ProblemDomain.FISCAL,
    )
    result = DataRequirementCompiler().compile_obligation_basis(
        intent=intent,
        authority_profile=UniversalAuthorityProfile(profile_id="admin", authority_type=level),
        concept_spine_refs=PolicyGrammarConceptSpineRefs(
            concept_spine_ref="cas://concept-spine/unscoped",
            jurisdiction_spine_ref="cas://jurisdiction/unscoped",
            canonical_concept_refs=("concept://unscoped",),
        ),
        run_id="unscoped-credit",
        generated_at=NOW,
        intent_text=intent.text,
    )

    assert result.case.status == "blocked"
    assert result.case.blockers[0].facet_name == "geography_predicate"
    assert result.case.blockers[0].details["semantic_scope_provenance"] == "not_established"
    terms = result.case.blockers[0].details.get("conflicting_region_terms", [])
    assert terms == (["national", "rural"] if "rural and national" in scope else [])
    assert result.facets is None and result.rule_catalog is None and result.obligation_graph is None


def test_legacy_scenario_fallback_preserves_scope_profile_declaration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def compile_without_facets(
        _self: object,
        *,
        intent: PolicyGrammarIntent,
        authority_profile: UniversalAuthorityProfile,
        concept_spine_refs: PolicyGrammarConceptSpineRefs,
    ) -> SimpleNamespace:
        del intent, authority_profile, concept_spine_refs
        return SimpleNamespace(facets=None)

    monkeypatch.setattr(compiler_module.PolicyGrammarCompiler, "compile", compile_without_facets)
    profile = {
        "profile_id": "future:ua:2026",
        "jurisdiction": "UA",
        "time_window": {"start": "2026-01-01", "end": "2026-12-31"},
        "required_constructs": ["firm_survival"],
        "candidate_construct_proposals": ["candidate_only_future_construct"],
    }

    report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": "legacy_profile_case",
            "text": "A neutral policy statement.",
            "expected_evidence_contract": {
                "admissible_data_source_families": ["health_panel"],
            },
            "scenario_profile": profile,
        }
    )

    assert len(report.specs) == 1
    assert report.specs[0].required_data_families == ("health_panel",)
    assert report.specs[0].metadata["scope_profile"] == profile


def test_legacy_scope_profile_carries_only_explicit_time_role_and_granularity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def compile_without_facets(
        _self: object,
        *,
        intent: PolicyGrammarIntent,
        authority_profile: UniversalAuthorityProfile,
        concept_spine_refs: PolicyGrammarConceptSpineRefs,
    ) -> SimpleNamespace:
        del intent, authority_profile, concept_spine_refs
        return SimpleNamespace(facets=None)

    monkeypatch.setattr(compiler_module.PolicyGrammarCompiler, "compile", compile_without_facets)
    profile = {
        "profile_id": "future:ua:2026",
        "jurisdiction": "UA",
        "time_window": {"start": "2026-01-01", "end": "2026-12-31"},
        "time_role": "valid_time",
        "granularity": "annual",
    }

    report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": "explicit_temporal_scope",
            "text": "A neutral policy statement.",
            "expected_evidence_contract": {
                "admissible_data_source_families": ["health_panel"],
            },
            "scenario_profile": profile,
        }
    )

    assert len(report.specs) == 1
    assert report.specs[0].scope.time_role == "valid_time"
    assert report.specs[0].metadata["scope_profile"] == {
        **profile,
        "required_constructs": [],
        "candidate_construct_proposals": [],
    }


@pytest.mark.parametrize(
    ("scenario", "expected_state"),
    [
        ({"scenario_id": "missing_frontier", "text": "No required family."}, "not_supplied"),
        (
            {
                "scenario_id": "empty_frontier",
                "text": "No required family.",
                "expected_evidence_contract": {
                    "admissible_data_source_families": [],
                },
            },
            "explicit_empty",
        ),
    ],
)
def test_legacy_family_frontier_missing_and_empty_never_invent_production_data(
    monkeypatch: pytest.MonkeyPatch,
    scenario: dict[str, object],
    expected_state: str,
) -> None:
    def compile_without_facets(
        _self: object,
        *,
        intent: PolicyGrammarIntent,
        authority_profile: UniversalAuthorityProfile,
        concept_spine_refs: PolicyGrammarConceptSpineRefs,
    ) -> SimpleNamespace:
        del intent, authority_profile, concept_spine_refs
        return SimpleNamespace(facets=None)

    monkeypatch.setattr(compiler_module.PolicyGrammarCompiler, "compile", compile_without_facets)
    report = DataRequirementCompiler().compile_for_scenario(scenario)

    assert report.specs == ()
    assert report.legacy_admissible_data_source_families == ()
    assert report.metadata["family_declaration"] == expected_state
    assert "production_data" not in report.metadata.values()


def test_legacy_family_frontier_rejects_malformed_entries() -> None:
    with pytest.raises(compiler_module.ScenarioFamilyDeclarationInputError):
        compiler_module._legacy_scenario_family_declaration(
            {
                "expected_evidence_contract": {
                    "admissible_data_source_families": ["health_panel", None],
                },
            }
        )


def test_profile_only_required_resolution_reaches_n7_gap_and_planner_record() -> None:
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionWorldSnapshot,
        RecordedAcquisitionOwnerGateway,
        plan_requirement_gap_acquisition,
        requirement_gaps_from_compiled_specs,
        run_acquisition_closed_loop,
    )

    scenario = {
        "scenario_id": "profile_only_n7",
        "request": "A neutral policy statement.",
        "domain_hint": "general",
        "expected_evidence_contract": {"admissible_data_source_families": []},
        "scenario_profile": {
            "profile_id": "profile:controlled-n7",
            "required_constructs": ["scope_only_unique_probe"],
            "candidate_construct_proposals": ["candidate_only_future_construct"],
        },
    }
    report = DataRequirementCompiler(
        capability_resolver=_RecordingCapabilityResolver()
    ).compile_for_scenario(scenario)

    assert report.capability_requirement_resolutions is not None
    resolution = next(
        item
        for item in report.capability_requirement_resolutions
        if item.query.construct == "scope_only_unique_probe"
    )
    gaps = requirement_gaps_from_compiled_specs(
        data_requirement_specs=report.specs,
        capability_requirement_resolutions=report.capability_requirement_resolutions,
    )
    gap = next(
        item
        for item in gaps
        if any(
            row.query.requirement_id == resolution.query.requirement_id
            for row in (item.capability_requirement_resolutions or ())
        )
    )
    assert gap.scenario_requirement_refs == (
        resolution.query.requirement_id,
        "construct:scope_only_unique_probe",
    )
    assert "compiled_data_requirement_spec_missing" in gap.missing_requirement_fields
    assert gap.capability_requirement_resolutions == (resolution,)

    planner = plan_requirement_gap_acquisition(
        run_id="profile-only-n7",
        requirement_gaps=gaps,
    )
    record = next(
        item
        for item in planner.acquisition_records
        if item.compiled_requirement_ref == resolution.query.requirement_id
    )
    assert record.capability_requirement_resolutions == (resolution,)
    assert record.capability_requirement_resolutions[0].binding is not None
    assert record.capability_requirement_resolutions[0].binding.status == "selected_derived"

    receipt = run_acquisition_closed_loop(
        run_id="profile-only-n7-receipt",
        acquisition_request={"cycle_index": 1, "driver": "acquire_data:scope_only_unique_probe"},
        data_requirement_specs=report.specs,
        capability_requirement_resolutions=report.capability_requirement_resolutions,
        world_snapshot=AcquisitionWorldSnapshot(world_ref="world:profile-only-n7"),
        owner_gateway=RecordedAcquisitionOwnerGateway(artifacts_by_requirement={}),
    )
    receipt_record = next(
        item
        for item in receipt.planner_report.acquisition_records
        if item.compiled_requirement_ref == resolution.query.requirement_id
    )
    assert receipt.capability_requirement_resolutions == report.capability_requirement_resolutions
    assert receipt_record.capability_requirement_resolutions == (resolution,)
    assert receipt_record.capability_requirement_resolutions[0].query.construct == (
        "scope_only_unique_probe"
    )
    restored = type(receipt).model_validate(receipt.model_dump(mode="json"))
    assert restored.capability_requirement_resolutions == report.capability_requirement_resolutions
    restored_record = next(
        item
        for item in restored.planner_report.acquisition_records
        if item.compiled_requirement_ref == resolution.query.requirement_id
    )
    assert restored_record.capability_requirement_resolutions == (resolution,)


def test_profile_only_requirement_without_resolver_is_typed_not_established() -> None:
    report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": "unknown_profile_n7",
            "request": "A neutral policy statement.",
            "domain_hint": "general",
            "expected_evidence_contract": {"admissible_data_source_families": []},
            "scenario_profile": {
                "profile_id": "profile:unknown-n7",
                "required_constructs": ["firm_survival", "scope_only_unique_probe"],
            },
        }
    )

    assert report.capability_requirement_resolutions is not None
    assert tuple(row.query.construct for row in report.capability_requirement_resolutions) == (
        "firm_survival",
        "scope_only_unique_probe",
    )
    assert all(
        row.scope_profile_id == "profile:unknown-n7"
        for row in report.capability_requirement_resolutions
    )
    assert all(row.state == "not_established" for row in report.capability_requirement_resolutions)
    assert all(row.binding is None for row in report.capability_requirement_resolutions)
    assert all(
        row.reason_codes == ("capability_resolver_not_established",)
        for row in report.capability_requirement_resolutions
    )


def test_direct_and_profile_construct_sources_join_conjunctively() -> None:
    resolver = _RecordingCapabilityResolver()
    profile = {
        "profile_id": "profile:conjunctive-sources",
        "jurisdiction": "UA",
        "required_constructs": ["profile_top_unique_probe"],
        "candidate_construct_proposals": ["profile_candidate_only"],
    }
    context_profile = {
        "profile_id": "profile:conjunctive-sources",
        "jurisdiction": "UA",
        "required_constructs": ["profile_context_unique_probe"],
        "candidate_construct_proposals": ["context_candidate_only"],
    }
    scenario = {
        "scenario_id": "direct_and_profile_construct_sources",
        "request": "A neutral policy statement.",
        "domain_hint": "general",
        "expected_evidence_contract": {"admissible_data_source_families": ["health_panel"]},
        "scenario_profile": profile,
        "context": {"scope_profile": context_profile},
        "required_constructs": ["direct_required_unique_probe"],
        "construct_refs": ["direct_ref_unique_probe"],
        "candidate_construct_proposals": ["direct_candidate_only"],
    }

    report = DataRequirementCompiler(capability_resolver=resolver).compile_for_scenario(scenario)

    required = {
        "profile_top_unique_probe",
        "profile_context_unique_probe",
        "direct_required_unique_probe",
        "direct_ref_unique_probe",
    }
    queried = {query.construct for query in resolver.queries}
    assert required <= queried
    assert {"profile_candidate_only", "context_candidate_only", "direct_candidate_only"} <= set(
        report.metadata["candidate_construct_proposals"]
    )
    assert not queried.intersection(
        {"profile_candidate_only", "context_candidate_only", "direct_candidate_only"}
    )
    admitted = compiler_module._scenario_scope_profile(scenario)
    assert admitted is not None
    assert set(admitted.required_constructs) == required
    assert set(admitted.candidate_construct_proposals) == {
        "profile_candidate_only",
        "context_candidate_only",
        "direct_candidate_only",
    }


def test_malformed_direct_construct_source_is_typed_refused() -> None:
    with pytest.raises(compiler_module.ScenarioScopeProfileInputError) as raised:
        DataRequirementCompiler(capability_resolver=_fake_resolver()).compile_for_scenario(
            {
                "scenario_id": "malformed_direct_construct_source",
                "request": "A neutral policy statement.",
                "domain_hint": "general",
                "required_constructs": {"not": "a sequence"},
            }
        )

    assert raised.value.code == "scenario_scope_profile_invalid"
    assert raised.value.reason_code == "profile_constructs_wrong_type"
    assert raised.value.field_path == "scenario.required_constructs"


_PROFILE_SOURCE_PATHS = (
    *compiler_module._SCENARIO_PROFILE_TOP_LEVEL_ALIASES,
    *(f"context.{alias}" for alias in compiler_module._SCENARIO_PROFILE_CONTEXT_ALIASES),
)
_PROFILE_CONSTRUCT_ALIASES = tuple(
    dict.fromkeys(
        (
            *compiler_module._SCENARIO_PROFILE_REQUIRED_CONSTRUCT_ALIASES,
            *compiler_module._SCENARIO_PROFILE_CANDIDATE_CONSTRUCT_ALIASES,
        )
    )
)
_NULL_CONSTRUCT_ALIAS_PATHS = (
    *(
        ("scenario", alias)
        for alias in (
            *compiler_module._SCENARIO_DIRECT_REQUIRED_CONSTRUCT_ALIASES,
            *compiler_module._SCENARIO_DIRECT_CANDIDATE_CONSTRUCT_ALIASES,
        )
    ),
    *tuple(
        (profile_path, field_name)
        for profile_path in _PROFILE_SOURCE_PATHS
        for field_name in _PROFILE_CONSTRUCT_ALIASES
    ),
)


@pytest.mark.parametrize(
    ("source_path", "field_name"),
    _NULL_CONSTRUCT_ALIAS_PATHS,
    ids=lambda value: str(value),
)
def test_present_null_construct_alias_is_typed_refused_across_all_sources(
    source_path: str,
    field_name: str,
) -> None:
    scenario: dict[str, object] = {
        "scenario_id": "present_null_construct_alias",
        "request": "A neutral policy statement.",
        "domain_hint": "general",
    }
    if source_path == "scenario":
        scenario[field_name] = None
    else:
        profile = {"profile_id": "profile:present-null", field_name: None}
        if source_path.startswith("context."):
            alias = source_path.removeprefix("context.")
            scenario["context"] = {alias: profile}
        else:
            scenario[source_path] = profile

    with pytest.raises(compiler_module.ScenarioScopeProfileInputError) as raised:
        DataRequirementCompiler(capability_resolver=_fake_resolver()).compile_for_scenario(scenario)

    assert raised.value.code == "scenario_scope_profile_invalid"
    assert raised.value.reason_code == "profile_constructs_wrong_type"
    assert raised.value.field_path == f"{source_path}.{field_name}"


@pytest.mark.parametrize(
    ("source_path", "field_name", "malformed_value"),
    [
        ("scenario", "required_constructs", {"not": "a sequence"}),
        ("scenario", "construct_refs", [None]),
        ("scenario", "candidate_construct_proposals", [""]),
        ("scenario_profile", "required_constructs", {"not": "a sequence"}),
        ("context.scope_profile", "required_evidence_constructs", [None]),
        ("profile", "topic_proposals", [""]),
    ],
)
def test_wrong_type_or_invalid_construct_item_is_typed_refused(
    source_path: str,
    field_name: str,
    malformed_value: object,
) -> None:
    scenario: dict[str, object] = {
        "scenario_id": "malformed_construct_alias",
        "request": "A neutral policy statement.",
        "domain_hint": "general",
    }
    if source_path == "scenario":
        scenario[field_name] = malformed_value
    else:
        profile = {"profile_id": "profile:malformed-alias", field_name: malformed_value}
        if source_path.startswith("context."):
            alias = source_path.removeprefix("context.")
            scenario["context"] = {alias: profile}
        else:
            scenario[source_path] = profile

    with pytest.raises(compiler_module.ScenarioScopeProfileInputError) as raised:
        DataRequirementCompiler(capability_resolver=_fake_resolver()).compile_for_scenario(scenario)

    assert raised.value.reason_code in {
        "profile_constructs_wrong_type",
        "profile_construct_invalid",
    }


def test_construct_alias_strings_and_empty_sequences_remain_valid() -> None:
    parsed = compiler_module._scenario_scope_profile(
        {
            "required_constructs": "direct_single_construct",
            "candidate_construct_proposals": "direct_candidate",
            "scenario_profile": {
                "profile_id": "profile:string-aliases",
                "required_constructs": "profile_single_construct",
                "candidate_construct_proposals": "profile_candidate",
            },
        }
    )

    assert parsed is not None
    assert parsed.required_constructs == (
        "profile_single_construct",
        "direct_single_construct",
    )
    assert parsed.candidate_construct_proposals == (
        "profile_candidate",
        "direct_candidate",
    )

    empty_profile = compiler_module._scenario_scope_profile(
        {
            "scenario_profile": {
                "profile_id": "profile:empty-aliases",
                "required_constructs": [],
                "candidate_construct_proposals": (),
            }
        }
    )
    assert empty_profile is not None
    assert empty_profile.required_constructs == ()
    assert empty_profile.candidate_construct_proposals == ()
    assert (
        compiler_module._scenario_scope_profile({"required_constructs": (), "construct_refs": ()})
        is None
    )


def test_unestablished_scenario_authority_basis_cannot_be_promoted() -> None:
    with pytest.raises(ValueError, match="scenario_authority_basis_must_remain_unestablished"):
        DataRequirementBasisResolution(
            state="established",
            source="explicit_scenario_family_declaration",
            basis_grade="consumer_asserted",
            reason_codes=("scenario_authority_not_established",),
            source_refs=("scenario:unresolved-authority",),
        )


def test_unselected_scenario_proposal_stays_candidate_without_resolver_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = _RecordingCapabilityResolver()
    resolver_owners: list[object | None] = []
    original_compile = DataRequirementCompiler.compile_for_claim_ledger

    def track_probe_resolver(
        self: DataRequirementCompiler, **kwargs: Any
    ) -> DataRequirementCompilationReport:
        resolver_owners.append(self._capability_resolver)
        return original_compile(self, **kwargs)

    monkeypatch.setattr(DataRequirementCompiler, "compile_for_claim_ledger", track_probe_resolver)
    scenario = {
        "scenario_id": "candidate_only_does_not_suppress_requirements",
        "request": (
            "Create a concessional credit guarantee programme for displaced MSMEs in "
            "northern regions in 2026, funded by budget appropriation and delivered "
            "through partner banks to preserve employment."
        ),
        "domain_hint": "Fiscal support",
        "candidate_construct_proposals": ["candidate_only_future_construct"],
    }

    report = DataRequirementCompiler(capability_resolver=resolver).compile_for_scenario(scenario)

    assert len(resolver_owners) == len(PolicyLayerLevel) + 1
    assert resolver_owners[:-1] == [None] * len(PolicyLayerLevel)
    assert resolver_owners[-1] is resolver
    assert resolver.queries == []
    queried = {query.construct for query in resolver.queries}
    assert "candidate_only_future_construct" not in queried
    assert "candidate_only_future_construct" in report.metadata["candidate_construct_proposals"]
    candidate = report.metadata["candidate_only_semantic_constructs"]
    assert candidate["status"] in {"candidate_only", "not_established"}
    assert set(queried) == set(candidate["constructs"])
    assert report.specs == ()
    assert not report.legacy_admissible_data_source_families
    assert candidate["hypothetical_authority_layers"] == [layer.value for layer in PolicyLayerLevel]
    assert candidate["limitations"] == [
        "no_authority_layer_selected",
        "grammar_does_not_establish_complete_intent_semantics",
        "candidate_proposals_are_not_resolver_inputs",
    ]
    assert report.metadata["scenario_authority_resolution"]["authority_type"] is None
    assert report.metadata["scenario_authority_resolution"]["status"] == "not_established"
    assert report.requirement_basis.state == "not_established"
    assert candidate["rule_version_ref"] in report.rule_version_refs


def test_scenario_semantic_candidate_constructs_are_intersected_across_layers() -> None:
    per_layer = (
        ("shared_construct", "federal_only"),
        ("shared_construct", "state_only"),
        ("shared_construct", "local_only"),
        ("shared_construct", "organization_only"),
    )

    assert compiler_module._common_scenario_layer_constructs(per_layer) == ("shared_construct",)
    assert compiler_module._common_scenario_layer_constructs(()) == ()


@pytest.mark.parametrize("domain", list(ProblemDomain))
@pytest.mark.parametrize("spelling", ["value", "name", "policy_slug", "policy_words", "enum"])
def test_scenario_domain_spelling_has_one_canonical_route(
    domain: ProblemDomain, spelling: str
) -> None:
    raw: str | ProblemDomain = {
        "value": domain.value,
        "name": domain.name,
        "policy_slug": f"{domain.value}_policy",
        "policy_words": f"  {domain.name} Policy  ",
        "enum": domain,
    }[spelling]
    report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": "opaque:route",
            "text": "Preserve the declared policy question.",
            "domain": raw,
        }
    )

    resolution = report.metadata["scenario_domain_resolution"]
    assert resolution["canonical_domain"] == domain.value
    assert resolution["status"] == "resolved"
    assert resolution["raw_inputs"] == {"domain": domain.value if spelling == "enum" else raw}
    assert resolution["rule_version_ref"] in report.rule_version_refs


@pytest.mark.parametrize("raw", ["education_policy", "Education Policy", "education-policy"])
def test_education_domain_spelling_never_routes_to_fiscal(raw: str) -> None:
    report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": "opaque:education",
            "request": "Education for every child.",
            "domain": raw,
        }
    )
    resolution = report.metadata["scenario_domain_resolution"]
    assert resolution["canonical_domain"] == "education"
    assert resolution["canonical_domain"] != "fiscal"


@pytest.mark.parametrize("scenario_id", ["case-alpha", "fiscal-housing-health"])
@pytest.mark.parametrize("domain_fields", [{}, {"domain": "unknown_public_question"}])
def test_unknown_or_absent_domain_is_explicit_custom_without_lexical_authority(
    scenario_id: str, domain_fields: dict[str, str]
) -> None:
    report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": scenario_id,
            "text": "A fiscal housing health statement does not declare a domain.",
            "required_constructs": ["independent_required_construct"],
            **domain_fields,
        }
    )
    assert report.metadata["scenario_authority_resolution"]["status"] == "not_established"
    resolution = report.metadata["scenario_domain_resolution"]
    assert resolution["status"] == ("unresolved" if domain_fields else "not_supplied")
    assert resolution["raw_inputs"] == domain_fields
    assert report.capability_requirement_resolutions is not None
    assert [row.query.construct for row in report.capability_requirement_resolutions] == [
        "independent_required_construct"
    ]
    assert report.capability_requirement_resolutions[0].reason_codes == (
        "capability_resolver_not_established",
    )


@pytest.mark.parametrize(
    ("fields", "reason", "field"),
    [
        ({"domain": None}, "domain_wrong_type", "domain"),
        ({"domain": 123}, "domain_wrong_type", "domain"),
        ({"domain": []}, "domain_wrong_type", "domain"),
        ({"domain": ""}, "domain_empty", "domain"),
        ({"domain_hint": "  "}, "domain_empty", "domain_hint"),
        ({"domain": "education", "domain_hint": "fiscal"}, "domain_alias_conflict", "domain_hint"),
        ({"domain": "novel_a", "domain_hint": "novel_b"}, "domain_alias_conflict", "domain_hint"),
    ],
)
def test_scenario_domain_malformed_or_conflicting_input_refuses_before_grammar(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any], reason: str, field: str
) -> None:
    calls = []

    def grammar_boundary(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        return SimpleNamespace(facets=None)

    monkeypatch.setattr(compiler_module.PolicyGrammarCompiler, "compile", grammar_boundary)
    with pytest.raises(ValueError) as raised:
        DataRequirementCompiler().compile_for_scenario(
            {"scenario_id": "opaque:bad-domain", "text": "Keep the question.", **fields}
        )
    assert type(raised.value).__name__ == "ScenarioDomainInputError"
    assert raised.value.code == "scenario_domain_input_invalid"
    assert raised.value.reason_code == reason
    assert raised.value.field_path == field
    assert calls == []


def test_compatible_domain_aliases_preserve_both_raw_fields() -> None:
    report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": "same-domain-aliases",
            "text": "Investigate education outcomes.",
            "domain": "education_policy",
            "domain_hint": "Education Policy",
        }
    )
    assert report.metadata["scenario_domain_resolution"]["raw_inputs"] == {
        "domain": "education_policy",
        "domain_hint": "Education Policy",
    }
    assert report.metadata["scenario_domain_resolution"]["canonical_domain"] == "education"


@pytest.mark.parametrize("raw", ["health", "Health Care", "HEALTH_POLICY", "образование"])
def test_documented_domain_vocabulary_aliases_are_exact(raw: str) -> None:
    expected = "education" if raw == "образование" else "healthcare"
    report = DataRequirementCompiler().compile_for_scenario(
        {"scenario_id": "explicit-vocabulary", "text": "Keep the question.", "domain": raw}
    )
    assert report.metadata["scenario_domain_resolution"]["canonical_domain"] == expected


@pytest.mark.parametrize(
    "field",
    [
        "required_constructs",
        "required_evidence_constructs",
        "explicit_constructs",
        "construct_refs",
        "construct_ref",
    ],
)
def test_public_mapping_claim_refuses_unsupported_top_level_construct_shape(field: str) -> None:
    resolver = _RecordingCapabilityResolver()
    compiler = DataRequirementCompiler(capability_resolver=resolver)
    with pytest.raises(ValueError) as raised:
        compiler.compile_for_claim_ledger(
            run_id="unsupported-claim-shape",
            claim_ledger={
                "claims": [
                    {
                        "claim_id": "claim:shape",
                        "claim_use": "decision_support",
                        "text": "This declaration must not disappear.",
                        field: ["required_construct"],
                        "metadata": {"required_constructs": ["different_construct"]},
                    }
                ]
            },
            facet_snapshots=(),
        )
    assert type(raised.value).__name__ == "ClaimConstructDeclarationInputError"
    assert raised.value.code == "claim_construct_declaration_invalid"
    assert raised.value.reason_code == "unsupported_top_level_construct_declaration"
    assert raised.value.field_path == f"claims[0].{field}"
    assert resolver.queries == []


def test_public_mapping_claim_metadata_reaches_actual_governed_resolver() -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    resolver = RequirementToCapabilityResolver.governed_fixture()
    report = DataRequirementCompiler(capability_resolver=resolver).compile_for_claim_ledger(
        run_id="supported-claim-metadata",
        claim_ledger={
            "claims": [
                {
                    "claim_id": "claim:metadata",
                    "claim_use": "decision_support",
                    "text": "Preserve this required construct without authority inflation.",
                    "metadata": {"required_constructs": ["firm_survival"]},
                }
            ]
        },
        facet_snapshots=(),
    )
    assert report.capability_requirement_resolutions is not None
    assert len(report.capability_requirement_resolutions) == 1
    row = report.capability_requirement_resolutions[0]
    assert row.query.construct == "firm_survival"
    assert row.binding is not None
    assert row.binding.capability_index_ref == resolver.capability_index_ref
    assert row.state == "binding_returned"
    # A real resolver can reject the mismatched generic scope; this confirms the
    # input contract, not admission of the old governed pilot as a new resource.
    assert row.binding.authority_envelope_result != "passed"


def test_new_domain_rule_preserves_current_raw_input_and_changes_bound_identity(
    tmp_path: Path,
) -> None:
    first = {
        "scenario_id": "domain-rule",
        "request": "Explore a policy question.",
        "domain": "novel_question",
        "required_constructs": ["unavailable_construct"],
    }
    compiler = DataRequirementCompiler()
    report = compiler.compile_for_scenario(first)
    changed = compiler.compile_for_scenario({**first, "domain": "another_novel_question"})
    assert report.schema_version == "policyos.data_requirement_compilation.v2"
    resolution = report.metadata["scenario_domain_resolution"]
    assert resolution["raw_inputs"] == {"domain": "novel_question"}
    assert resolution["canonical_domain"] == "custom"
    assert resolution["status"] == "unresolved"
    assert resolution["rule_version_ref"] == "policyos.data_requirement.scenario_domain.v1"
    assert resolution["rule_version_ref"] in report.rule_version_refs
    assert changed.input_content_hash != report.input_content_hash
    assert changed.requirement_basis.basis_grade == "not_established"
    path = write_data_requirement_compilation_report(report, tmp_path)
    fresh = parse_data_requirement_compilation_report(path.read_bytes())
    assert fresh.metadata["scenario_domain_resolution"] == resolution
    assert fresh.rule_version_refs == report.rule_version_refs
    assert (
        data_requirement_compilation_audit_surface(fresh)["metadata"]
        == report.model_dump(mode="json")["metadata"]
    )


def test_v2_source_bytes_roundtrip_and_retention_removal_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # This is a declared current producer fixture, not a claimed historical V2
    # capture. Whitespace/order are part of the already-selected artifact bytes.
    produced = DataRequirementCompiler().compile_for_scenario(
        {"scenario_id": "raw-bytes-café", "text": "Preserve this source.", "domain": "custom"}
    )
    original = (
        json.dumps(produced.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))
        + " \r\n"
    ).encode("utf-8")
    parsed = parse_data_requirement_compilation_report(original)
    path = write_data_requirement_compilation_report(parsed, tmp_path / "intact")
    assert path.read_bytes() == original
    assert path.name == f"sha256-{hashlib.sha256(original).hexdigest()}-data-requirements.json"
    fresh = parse_data_requirement_compilation_report(path.read_bytes())
    assert fresh.original_bytes == original
    assert fresh.input_content_hash == produced.input_content_hash

    with monkeypatch.context() as control:
        control.setattr(
            DataRequirementCompilationReport, "original_bytes", property(lambda _: None)
        )
        removed = write_data_requirement_compilation_report(parsed, tmp_path / "removed")
        assert removed.read_bytes() != original
        assert json.loads(removed.read_bytes()) == json.loads(original)
    restored = write_data_requirement_compilation_report(parsed, tmp_path / "restored")
    assert restored.read_bytes() == original

    changed = parsed.model_copy(update={"metadata": {**parsed.metadata, "changed": True}})
    changed_path = write_data_requirement_compilation_report(changed, tmp_path / "intact")
    assert changed_path != path
    assert json.loads(changed_path.read_bytes())["metadata"]["changed"] is True
    assert path.read_bytes() == original
    # A clobbered physical artifact is not blessed by retained source metadata.
    path.write_bytes(b"tampered artifact")
    with pytest.raises(ValueError, match="data_requirement_report_content_conflict"):
        write_data_requirement_compilation_report(parsed, tmp_path / "intact")
    assert path.read_bytes() == b"tampered artifact"


def test_pre_domain_v2_source_replay_roundtrips_in_fresh_current_reader(
    tmp_path: Path,
) -> None:
    """Preserve one exact pre-domain-provenance V2 writer replay in a fresh reader."""

    fixture_path = (
        Path(__file__).resolve().parents[2]
        / "_data/data_requirement/req01/pre-domain-source-replay-v2.json"
    )
    original = fixture_path.read_bytes()
    original_sha256 = hashlib.sha256(original).hexdigest()
    assert len(original) == 3590
    assert original_sha256 == "1e816f7da651d4694aa29e7b52d0ec06d184fe8f788a01e3229aa215a232dd79"

    # This raw input was compiled and persisted by the public producer/serializer at
    # 63706888af4676c49a84150cf8bc1c5523b7f93c / 659f4a103edb50aeb60f725aa1380a58da5e6f14.
    # It is a historical-source replay, not recovered archived production bytes.
    scenario = {
        "scenario_id": "opaque:req01-pre-domain-v2-replay",
        "text": "Evaluate a fiscal intervention for education policy.",
        "domain": "Education Policy",
        "scope_profile": {
            "profile_id": "scope:req01-pre-domain-v2-replay:v1",
            "jurisdiction": "UA",
            "population": "low_income_households",
            "entity_scope": "household",
            "time_window": {"start": "2023-01-01", "end": "2024-12-31"},
            "time_role": "observation_time",
            "granularity": "annual",
            "required_constructs": ["employment_status"],
        },
    }
    scenario_bytes = (
        json.dumps(scenario, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    assert hashlib.sha256(scenario_bytes).hexdigest() == (
        "7628ce10d3cf176cee43c4f57f5959866a04b16423e3fe24d7443528536293d6"
    )

    payload = json.loads(original)
    assert payload["schema_version"] == "policyos.data_requirement_compilation.v2"
    assert payload["scenario_id"] == scenario["scenario_id"]
    assert payload["input_content_hash"] == (
        "sha256:46e0499b6b95c8ab322b9044813177a69087eca46286c4d5b34868faa6502a5a"
    )
    assert payload["rule_version_refs"] == ["policyos.data_requirement.compiler.v2"]
    assert "scenario_domain_resolution" not in payload["metadata"]
    assert payload["requirement_basis"]["state"] == "not_established"
    assert payload["requirement_basis"]["basis_grade"] == "not_established"
    assert payload["requirement_basis"]["reason_codes"] == ["legacy_report_basis_not_carried"]
    assert payload["specs"] == []
    (resolution,) = payload["capability_requirement_resolutions"]
    assert resolution["state"] == "not_established"
    assert resolution["scope_profile_id"] == scenario["scope_profile"]["profile_id"]
    assert resolution["query"]["construct"] == "employment_status"
    assert resolution["query"]["geography"] == "UA"
    assert resolution["query"]["time_window"] == scenario["scope_profile"]["time_window"]

    current_source_root = Path(compiler_module.__file__).resolve().parents[2]
    reader_probe = textwrap.dedent(
        """
        import hashlib, importlib, json, sys
        from pathlib import Path
        from polisyos.data_requirement import (
            DataRequirementCompilationReport, data_requirement_compilation_audit_surface,
            parse_data_requirement_compilation_report, write_data_requirement_compilation_report,
        )
        fixture, output_dir = map(Path, sys.argv[1:3])
        expected_digest, expected_input_hash, source_root = sys.argv[3:]
        raw = fixture.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == expected_digest
        module = Path(importlib.import_module("polisyos.data_requirement.compiler").__file__).resolve()
        assert module == Path(source_root) / "polisyos/data_requirement/compiler.py"
        report = parse_data_requirement_compilation_report(raw)
        assert type(report) is DataRequirementCompilationReport
        assert report.original_bytes == raw and report.input_content_hash == expected_input_hash
        document = json.loads(raw)
        assert report.scenario_id == document["scenario_id"]
        assert report.rule_version_refs == tuple(document["rule_version_refs"])
        assert report.metadata == document["metadata"]
        assert report.requirement_basis.state == "not_established"
        assert "scenario_domain_resolution" not in report.metadata
        surface = data_requirement_compilation_audit_surface(raw)
        assert surface["input_content_hash"] == expected_input_hash
        assert surface["rule_version_refs"] == document["rule_version_refs"]
        assert surface["requirement_basis"] == report.requirement_basis.model_dump(mode="json")
        written = write_data_requirement_compilation_report(report, output_dir)
        assert written.read_bytes() == raw
        written.write_bytes(b"tampered report")
        try:
            write_data_requirement_compilation_report(report, output_dir)
        except ValueError as exc:
            assert "data_requirement_report_content_conflict" in str(exc)
        else:
            raise AssertionError("writer accepted clobbered historical V2 bytes")
        assert written.read_bytes() == b"tampered report" and fixture.read_bytes() == raw
        print(json.dumps({
            "status": "PASS", "module": str(module), "report_sha256": expected_digest
        }))
        """
    )
    product_root = current_source_root.parent
    child_environment = os.environ.copy()
    child_environment.pop("PYTHONHOME", None)
    child_environment["PYTHONPATH"] = str(current_source_root)
    child_environment["PYTHONNOUSERSITE"] = "1"
    child_environment["PYTHONDONTWRITEBYTECODE"] = "1"
    child_environment["OMP_NUM_THREADS"] = "1"
    child_environment["OPENBLAS_NUM_THREADS"] = "1"
    child_environment["MKL_NUM_THREADS"] = "1"
    child = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            reader_probe,
            str(fixture_path),
            str(tmp_path / "fresh-current-reader"),
            original_sha256,
            payload["input_content_hash"],
            str(current_source_root),
        ],
        cwd=product_root,
        env=child_environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert child.returncode == 0, child.stdout + "\n" + child.stderr
    result = json.loads(child.stdout)
    assert result["status"] == "PASS"
    assert result["module"] == str(current_source_root / "polisyos/data_requirement/compiler.py")
    assert result["report_sha256"] == original_sha256


def _declared_source_scenario(construct: str, population: str) -> dict[str, Any]:
    return {
        "scenario_id": "candidate-source-scope",
        "text": "Evaluate education policy using explicitly declared annual country context.",
        "domain": "education_policy",
        "scope_profile": {
            "profile_id": "scope:candidate-source-usa-2024:v1",
            "jurisdiction": "USA",
            "population": population,
            "entity_scope": "country",
            "time_window": {"start": "2024-01-01", "end": "2024-12-31"},
            "time_role": "observation_time",
            "granularity": "annual",
            "required_constructs": [construct],
        },
    }


@pytest.mark.parametrize(
    ("construct", "population", "family"),
    [
        ("economic.gdp", "national_economy", "wdi_nominal_gdp_annual"),
        ("labor.unemployment_rate", "total_labor_force", "wdi_unemployment_laborforce_annual"),
    ],
)
def test_actual_governed_source_discovery_keeps_claim_binding_and_declared_scope(
    construct: str,
    population: str,
    family: str,
    tmp_path: Path,
) -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    resolver = RequirementToCapabilityResolver.governed_fixture()
    report = DataRequirementCompiler(
        capability_resolver=resolver, require_capability_index=True
    ).compile_for_scenario(_declared_source_scenario(construct, population))
    assert report.specs
    assert {item.required_data_families for item in report.specs} == {(family,)}
    assert all(item.scope.population == population for item in report.specs)
    (resolution,) = report.capability_requirement_resolutions
    assert resolution.query.construct == construct
    assert resolution.query.entity_scope == "country"
    assert resolution.query.population_filter == {"type": population}
    assert resolution.query.geography == "USA"
    assert resolution.query.time_window.start == "2024-01-01"
    assert resolution.query.time_window.end == "2024-12-31"
    assert resolution.query.claim_use == "claim_evidence_closeout"
    assert "candidate_unverified" in resolution.query.forbidden_evidence_modes
    assert resolution.binding.status.startswith("blocked_")
    assert resolver.resolve(resolution.query).satisfies_claim_evidence is False
    discovery = resolution.candidate_discovery
    assert discovery is not None and discovery.query == resolution.query
    assert len(discovery.candidates) == 1
    assert discovery.candidates[0].scope["population"] == population
    assert discovery.rule_version_ref in report.rule_version_refs
    assert discovery.satisfies_claim_evidence is False
    path = write_data_requirement_compilation_report(report, tmp_path)
    fresh = parse_data_requirement_compilation_report(path.read_bytes())
    assert fresh.capability_requirement_resolutions == report.capability_requirement_resolutions
    assert (
        fresh.capability_requirement_resolutions[0].candidate_discovery.candidates[0].content_digest
        == discovery.candidates[0].content_digest
    )


def test_optional_discovery_removal_or_outage_preserves_full_claim_result() -> None:
    from polisyos.core.contracts.capability_resolution import (
        CapabilitySourceDiscoveryUnavailableError,
    )
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    actual = RequirementToCapabilityResolver.governed_fixture()
    scenario = _declared_source_scenario("economic.gdp", "national_economy")
    full = DataRequirementCompiler(capability_resolver=actual).compile_for_scenario(scenario)

    class AuthorityOnly:
        def resolve(self, query):
            return actual.resolve(query)

    class Unavailable(AuthorityOnly):
        def discover_sources(self, query):
            raise CapabilitySourceDiscoveryUnavailableError("declared_index_backend_unavailable")

    removed = DataRequirementCompiler(capability_resolver=AuthorityOnly()).compile_for_scenario(
        scenario
    )
    unavailable = DataRequirementCompiler(capability_resolver=Unavailable()).compile_for_scenario(
        scenario
    )
    (source_resolution,) = full.capability_requirement_resolutions
    for report in (removed, unavailable):
        (resolution,) = report.capability_requirement_resolutions
        assert resolution.query == source_resolution.query
        assert resolution.binding == source_resolution.binding
        assert resolution.candidate_discovery is None
        assert "candidate_discovery" not in resolution.model_dump(mode="json")
        assert report.specs == full.specs
    assert unavailable.capability_requirement_resolutions[0].reason_codes == (
        "candidate_source_discovery_unavailable",
        "declared_index_backend_unavailable",
    )
    assert removed.capability_requirement_resolutions[0].reason_codes == ()
    assert source_resolution.candidate_discovery.candidates


@pytest.mark.parametrize("mutation", ["claim", "admission", "query", "index"])
def test_compiler_revalidates_optional_discovery_not_frozen_instance(mutation: str) -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    actual = RequirementToCapabilityResolver.governed_fixture()

    class Tampered:
        def resolve(self, query):
            return actual.resolve(query)

        def discover_sources(self, query):
            discovery = actual.discover_sources(query)
            change = {
                "claim": {"satisfies_claim_evidence": True},
                "admission": {"requires_native_source_admission": False},
                "query": {
                    "query": query.model_copy(update={"requirement_id": "wrong-requirement"})
                },
                "index": {"capability_index_ref": "wrong-index"},
            }[mutation]
            return discovery.model_copy(update=change)

    with pytest.raises(ValueError):
        DataRequirementCompiler(capability_resolver=Tampered()).compile_for_scenario(
            _declared_source_scenario("economic.gdp", "national_economy")
        )


@pytest.mark.parametrize("field", ["population", "entity_scope"])
def test_declared_scope_new_fields_reject_malformed_or_conflicting_aliases(field: str) -> None:
    scenario = _declared_source_scenario("economic.gdp", "national_economy")
    scenario["scope_profile"][field] = 17
    with pytest.raises(
        compiler_module.ScenarioScopeProfileInputError, match="profile_text_invalid"
    ):
        DataRequirementCompiler().compile_for_scenario(scenario)
    scenario = _declared_source_scenario("economic.gdp", "national_economy")
    scenario["scope_profile"]["scope"] = {field: "different"}
    with pytest.raises(
        compiler_module.ScenarioScopeProfileInputError, match=f"profile_{field}_alias_conflict"
    ):
        DataRequirementCompiler().compile_for_scenario(scenario)


@pytest.mark.parametrize("extra_family", ["wdi_nominal_gdp_annual", "unmapped_policy_panel"])
def test_grammar_unavailable_candidate_merge_does_not_upgrade_legacy_denominator(
    extra_family: str,
) -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    scenario = _declared_source_scenario("economic.gdp", "national_economy")
    scenario["expected_evidence_contract"] = {"admissible_data_source_families": [extra_family]}
    report = DataRequirementCompiler(
        capability_resolver=RequirementToCapabilityResolver.governed_fixture()
    ).compile_for_scenario(scenario)
    families = [family for spec in report.specs for family in spec.required_data_families]
    assert families.count("wdi_nominal_gdp_annual") == 1
    canonical = next(
        spec for spec in report.specs if spec.required_data_families == ("wdi_nominal_gdp_annual",)
    )
    assert canonical.metadata["family_derivation"] == "capability_resolver"
    assert report.metadata["grammar_facets_status"] == "not_established"
    (resolution,) = report.capability_requirement_resolutions
    assert resolution.binding.status.startswith("blocked_")
    assert resolution.candidate_discovery.satisfies_claim_evidence is False
    if extra_family == "unmapped_policy_panel":
        assert set(families) == {"wdi_nominal_gdp_annual", "unmapped_policy_panel"}
        assert report.requirement_basis.source == "explicit_scenario_family_declaration"
        assert report.requirement_basis.basis_grade == "consumer_asserted"
    else:
        assert families == ["wdi_nominal_gdp_annual"]
        assert report.requirement_basis.source == "governed_capability_resolution"
        assert report.requirement_basis.basis_grade == "recomputed"


def test_candidate_family_projection_replays_without_becoming_effectively_admissible(
    tmp_path: Path,
) -> None:
    """Historical declared families survive readback while changed specs stay non-authoritative."""
    scenario = _declared_source_scenario("economic.gdp", "national_economy")
    scenario["expected_evidence_contract"] = {
        "admissible_data_source_families": ["declared_candidate_panel"]
    }
    original = DataRequirementCompiler().compile_for_scenario(scenario)
    assert original.requirement_basis.basis_grade == "consumer_asserted"
    assert original.legacy_admissible_data_source_families == ("declared_candidate_panel",)

    changed_spec = original.specs[0].model_copy(
        update={"required_data_families": ("different_compiled_panel",)}
    )
    mixed = original.model_copy(update={"specs": (changed_spec,)})
    path = write_data_requirement_compilation_report(mixed, tmp_path)
    raw = path.read_bytes()
    reopened = parse_data_requirement_compilation_report(raw)

    assert reopened.original_bytes == raw
    assert reopened.legacy_admissible_data_source_families == ("declared_candidate_panel",)
    assert reopened.metadata["declared_legacy_data_source_families"] == ["declared_candidate_panel"]
    assert reopened.declared_candidate_data_source_families == ("declared_candidate_panel",)
    assert reopened.specs[0].required_data_families == ("different_compiled_panel",)
    assert reopened.requirement_basis.basis_grade == "consumer_asserted"
    assert reopened.effective_admissible_data_source_families == ()

    forged = mixed.model_dump(mode="json")
    forged["legacy_admissible_data_source_families"] = ["undeclared_panel"]
    with pytest.raises(ValidationError, match="inferred_candidate_family_not_admissible"):
        DataRequirementCompilationReport.model_validate(forged)

    recomputed = mixed.model_dump(mode="json")
    recomputed["requirement_basis"] = {
        **original.requirement_basis.model_dump(mode="json"),
        "source": "governed_capability_resolution",
        "basis_grade": "recomputed",
        "reason_codes": ["governed_capability_basis_resolved"],
    }
    with pytest.raises(ValidationError, match="inferred_candidate_family_not_admissible"):
        DataRequirementCompilationReport.model_validate(recomputed)


@pytest.mark.parametrize(
    ("construct", "population", "source_family", "world_slot"),
    [
        ("economic.gdp", "national_economy", "wdi_nominal_gdp_annual", "global.gdp"),
        (
            "economic.consumer_price_index",
            "national_economy",
            "wdi_consumer_price_index_annual",
            "global.consumer_price_index",
        ),
        (
            "labor.unemployment_rate",
            "total_labor_force",
            "wdi_unemployment_laborforce_annual",
            "global.unemployment_rate",
        ),
    ],
)
def test_declared_world_slot_joins_exact_canonical_construct_need(
    construct: str,
    population: str,
    source_family: str,
    world_slot: str,
) -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    scenario = _declared_source_scenario(construct, population)
    if construct == "economic.consumer_price_index":
        scenario["scenario_id"] = "lane01-x03-cpi-ukr-2024"
        scenario["domain"] = "economic"
        scenario["text"] = (
            "Use Ukraine's annual 2024 consumer price index level, based on 2010=100."
        )
        scenario["scope_profile"].update(
            {
                "profile_id": "scope:lane01-cpi-ukr-2024:v1",
                "jurisdiction": "UKR",
                "time_window": {"start": "2024-01-01", "end": "2024-12-31"},
            }
        )
    scenario["expected_evidence_contract"] = {"admissible_data_source_families": [world_slot]}
    resolver = RequirementToCapabilityResolver.governed_fixture()
    report = DataRequirementCompiler(capability_resolver=resolver).compile_for_scenario(scenario)
    # The slot declaration is the same declared need only through the actual
    # content-bound source mapping, never because names or families look alike.
    assert [spec.required_data_families for spec in report.specs] == [(source_family,)]
    matches = compiler_module.compiled_requirements_for_world_slot(
        world_slot=world_slot,
        specs=report.specs,
        capability_resolutions=report.capability_requirement_resolutions,
    )
    assert len(matches) == 1
    spec = matches[0]
    (resolution,) = report.capability_requirement_resolutions
    assert resolution.query.source_family_alias == source_family
    assert spec.metadata["capability_binding"]["requirement_id"] == resolution.query.requirement_id
    assert spec.metadata["capability_binding"]["construct_ref"] == f"construct:{construct}"
    assert spec.metadata["construct_ref"] == f"construct:{construct}"
    assert resolution.binding.status.startswith("blocked_")
    assert resolver.resolve(resolution.query).satisfies_claim_evidence is False
    assert report.requirement_basis.basis_grade == "recomputed"
    assert report.metadata["declared_legacy_data_source_families"] == [world_slot]
    assert "policyos.data_requirement.world_slot_projection.v1" in report.rule_version_refs
    assert (
        "scenario-family-construct-row:repo://architecture/policy_design_case/"
        "layer2_s3_governed_capability_rows.json#scenario-family/"
        f"{source_family}"
    ) in report.rule_version_refs


def test_cpi_index_world_slot_rejects_the_growth_series_descriptor() -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    world_slot = "global.consumer_price_index"
    scenario = _declared_source_scenario("economic.consumer_price_index", "national_economy")
    scenario["scenario_id"] = "lane01-x03-cpi-ukr-2024"
    scenario["domain"] = "economic"
    scenario["scope_profile"]["profile_id"] = "scope:lane01-cpi-ukr-2024:v1"
    scenario["scope_profile"].update(
        {"jurisdiction": "UKR", "time_window": {"start": "2024-01-01", "end": "2024-12-31"}}
    )
    scenario["expected_evidence_contract"] = {"admissible_data_source_families": [world_slot]}

    actual = RequirementToCapabilityResolver.governed_fixture()
    cpi = next(
        capability
        for capability in actual.capabilities
        if capability.construct_id == "economic.consumer_price_index"
    )
    (asset,) = cpi.source_assets
    wrong_rate_metadata = {
        **asset.metadata,
        "catalog_fetch_binding": {
            **asset.metadata["catalog_fetch_binding"],
            "dataset_id": "FP.CPI.TOTL.ZG",
            "metric_id": "consumer_price_index_growth",
        },
        "canonical_unit": "percent",
        "indicator_id": "FP.CPI.TOTL.ZG",
        "raw_unit": "percent",
        "index_base_year": None,
        "target_world_slot": "global.consumer_price_inflation_rate",
    }
    wrong_rate = cpi.model_copy(
        update={
            "source_assets": (
                asset.model_copy(
                    update={
                        "metadata": wrong_rate_metadata,
                        "ref": "https://data.worldbank.org/indicator/FP.CPI.TOTL.ZG",
                    }
                ),
            )
        }
    )
    wrong_resolver = RequirementToCapabilityResolver(
        capabilities=tuple(
            wrong_rate if item.construct_id == "economic.consumer_price_index" else item
            for item in actual.capabilities
        ),
        failure_modes=actual.failure_modes,
        acquisition_strategies=actual.acquisition_strategies,
        conflicts=actual.conflicts,
        capability_index_ref=actual.capability_index_ref,
    )
    wrong_report = DataRequirementCompiler(capability_resolver=wrong_resolver).compile_for_scenario(
        scenario
    )
    (wrong_resolution,) = wrong_report.capability_requirement_resolutions
    (wrong_candidate,) = wrong_resolution.candidate_discovery.candidates
    assert wrong_candidate.source_assets[0]["metadata"]["indicator_id"] == "FP.CPI.TOTL.ZG"
    assert (
        wrong_candidate.source_assets[0]["metadata"]["target_world_slot"]
        == "global.consumer_price_inflation_rate"
    )
    wrong_matches = compiler_module.compiled_requirements_for_world_slot(
        world_slot=world_slot,
        specs=wrong_report.specs,
        capability_resolutions=wrong_report.capability_requirement_resolutions,
    )
    assert wrong_matches == ()
    assert wrong_report.metadata["candidate_world_slot_aliases"] == []
    assert wrong_report.requirement_basis.basis_grade == "consumer_asserted"


def test_world_slot_join_accepts_bare_binding_construct_identity() -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    report = DataRequirementCompiler(
        capability_resolver=RequirementToCapabilityResolver.governed_fixture()
    ).compile_for_scenario(_declared_source_scenario("economic.gdp", "national_economy"))
    (spec,) = report.specs
    (resolution,) = report.capability_requirement_resolutions
    assert resolution.binding is not None
    bare_binding = resolution.binding.model_copy(update={"construct_ref": "economic.gdp"})
    bare_resolution = resolution.model_copy(update={"binding": bare_binding})
    spec_payload = spec.model_dump(mode="json")
    metadata = dict(spec_payload["metadata"])
    metadata["capability_binding"] = bare_binding.model_dump(mode="json")
    metadata["construct_ref"] = "economic.gdp"
    bare_spec = DataRequirementSpec.model_validate({**spec_payload, "metadata": metadata})

    assert compiler_module.compiled_requirements_for_world_slot(
        world_slot="global.gdp",
        specs=(bare_spec,),
        capability_resolutions=(bare_resolution,),
    ) == (bare_spec,)


def test_world_slot_join_revalidates_foreign_candidate_construct_ref() -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    report = DataRequirementCompiler(
        capability_resolver=RequirementToCapabilityResolver.governed_fixture()
    ).compile_for_scenario(_declared_source_scenario("economic.gdp", "national_economy"))
    (spec,) = report.specs
    (resolution,) = report.capability_requirement_resolutions
    assert resolution.binding is not None
    discovery = resolution.candidate_discovery
    assert discovery is not None
    (candidate,) = discovery.candidates
    foreign_candidate = candidate.model_copy(
        update={"construct_ref": "construct:foreign.construct"}
    )
    foreign_discovery = discovery.model_copy(update={"candidates": (foreign_candidate,)})
    foreign_resolution = resolution.model_copy(update={"candidate_discovery": foreign_discovery})
    assert resolution.binding.construct_ref == spec.metadata["construct_ref"]

    with pytest.raises(ValueError, match="candidate_source_descriptor_construct_mismatch"):
        compiler_module.compiled_requirements_for_world_slot(
            world_slot="global.gdp",
            specs=(spec,),
            capability_resolutions=(foreign_resolution,),
        )


@pytest.mark.parametrize(
    "mutation",
    ["missing_slot", "foreign_dataset", "foreign_population", "missing_fetch"],
)
def test_world_slot_join_requires_actual_declared_source_binding(mutation: str) -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    original = RequirementToCapabilityResolver.governed_fixture()
    source = next(
        row for row in original.capabilities if row.construct_id == "labor.unemployment_rate"
    )
    (asset,) = source.source_assets
    metadata = {
        **asset.metadata,
        "catalog_fetch_binding": dict(asset.metadata["catalog_fetch_binding"]),
    }
    if mutation == "missing_slot":
        metadata.pop("target_world_slot")
    elif mutation == "foreign_dataset":
        metadata["catalog_fetch_binding"]["dataset_id"] = "wrong-dataset"
    elif mutation == "foreign_population":
        metadata["population_scope"] = "households"
    else:
        metadata.pop("catalog_fetch_binding")
    source = source.model_copy(
        update={"source_assets": (asset.model_copy(update={"metadata": metadata}),)}
    )
    resolver = RequirementToCapabilityResolver(
        capabilities=(source,), capability_index_ref=original.capability_index_ref
    )
    scenario = _declared_source_scenario("labor.unemployment_rate", "total_labor_force")
    scenario["expected_evidence_contract"] = {
        "admissible_data_source_families": ["global.unemployment_rate"]
    }
    report = DataRequirementCompiler(capability_resolver=resolver).compile_for_scenario(scenario)
    # The actual resolver regenerates the descriptor digest after this source
    # input mutation; retaining an old digest is not the refusal under test.
    (resolution,) = report.capability_requirement_resolutions
    assert resolution.candidate_discovery.candidates
    assert (
        compiler_module.compiled_requirements_for_world_slot(
            world_slot="global.unemployment_rate",
            specs=report.specs,
            capability_resolutions=report.capability_requirement_resolutions,
        )
        == ()
    )
    assert len(report.specs) == 2
    assert report.requirement_basis.basis_grade == "consumer_asserted"
    assert report.metadata["candidate_world_slot_aliases"] == []
    assert resolution.binding.status.startswith("blocked_")


def test_world_slot_join_refuses_foreign_slot_or_unbound_spec() -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    report = DataRequirementCompiler(
        capability_resolver=RequirementToCapabilityResolver.governed_fixture()
    ).compile_for_scenario(
        _declared_source_scenario("labor.unemployment_rate", "total_labor_force")
    )
    assert (
        compiler_module.compiled_requirements_for_world_slot(
            world_slot="global.gdp",
            specs=report.specs,
            capability_resolutions=report.capability_requirement_resolutions,
        )
        == ()
    )
    (spec,) = report.specs
    metadata = dict(spec.metadata)
    metadata.pop("capability_binding")
    unbound = DataRequirementSpec.model_validate(
        {**spec.model_dump(mode="json"), "metadata": metadata}
    )
    assert (
        compiler_module.compiled_requirements_for_world_slot(
            world_slot="global.unemployment_rate",
            specs=(unbound,),
            capability_resolutions=report.capability_requirement_resolutions,
        )
        == ()
    )


def test_world_slot_join_preserves_multiple_matching_claim_specs_as_ambiguous() -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    scenario = _declared_source_scenario("labor.unemployment_rate", "total_labor_force")
    scope_profile = compiler_module._scenario_scope_profile(scenario)
    report = DataRequirementCompiler(
        capability_resolver=RequirementToCapabilityResolver.governed_fixture()
    ).compile_for_claim_ledger(
        run_id="world-slot-two-claims",
        scenario_id=scenario["scenario_id"],
        facet_snapshots=(),
        scope_profile=scope_profile,
        claim_ledger={
            "claims": [
                {
                    "claim_id": claim_id,
                    "claim_family": "implementation",
                    "claim_type": "implementation",
                    "claim_use": "decision_support",
                    "text": "Use the declared annual labor-market source.",
                    "metadata": {"required_constructs": ["labor.unemployment_rate"]},
                }
                for claim_id in ("claim:one", "claim:two")
            ]
        },
    )
    resolutions = report.capability_requirement_resolutions or ()
    assert len(resolutions) == 3
    query_ids = {row.query.requirement_id for row in resolutions}
    assert len(query_ids) == 3
    assert len(report.specs) == 4
    assert len({spec.requirement_id for spec in report.specs}) == 4
    binding_ids = [spec.metadata["capability_binding"]["requirement_id"] for spec in report.specs]
    assert set(binding_ids) == query_ids
    global_query_id = next(
        query_id
        for query_id in query_ids
        if "claim-one" not in query_id and "claim-two" not in query_id
    )
    for claim_slug in ("claim-one", "claim-two"):
        claim_specs = tuple(
            spec for spec in report.specs if claim_slug.replace("-", ":") in spec.claim_id
        )
        assert len(claim_specs) == 2
        assert global_query_id in {
            spec.metadata["capability_binding"]["requirement_id"] for spec in claim_specs
        }
    matches = compiler_module.compiled_requirements_for_world_slot(
        world_slot="global.unemployment_rate",
        specs=report.specs,
        capability_resolutions=report.capability_requirement_resolutions,
    )
    assert len(matches) == 4
    assert {spec.claim_id for spec in matches} == {"claim:one", "claim:two"}


def test_global_and_claim_same_family_bindings_emit_unique_requirement_specs() -> None:
    resolver = _RecordingCapabilityResolver()
    report = DataRequirementCompiler(
        capability_resolver=resolver,
        scenario_family_construct_rows=(
            {
                "scenario_family": "shared_source_family",
                "construct": "labor.shared_indicator",
                "producer_ref": "rule://labor/shared-indicator",
            },
        ),
    ).compile_for_claim_ledger(
        run_id="ec01-global-claim-family",
        scenario_id="ec01-global-claim-family",
        scope_profile=compiler_module._ScenarioScopeProfile(
            profile_id="scope:global-and-claim",
            population="workers",
            jurisdiction="country-a",
            time_start="2024-01-01",
            time_end="2024-12-31",
            time_role="observation_time",
            granularity="annual",
            entity_scope="country",
            required_constructs=("labor.shared_indicator",),
        ),
        facet_snapshots=(),
        claim_ledger={
            "claims": [
                {
                    "claim_id": "claim:local-indicator",
                    "claim_family": "implementation",
                    "claim_type": "implementation",
                    "claim_use": "decision_support",
                    "text": "Claim-specific indicator use.",
                    "metadata": {"required_constructs": ["labor.shared_indicator"]},
                }
            ]
        },
    )

    assert len(resolver.queries) == 2
    assert len(report.capability_requirement_resolutions or ()) == 2
    assert len(report.specs) == 2
    assert len({spec.requirement_id for spec in report.specs}) == 2
    assert {spec.required_data_families for spec in report.specs} == {("shared_source_family",)}
    query_ids = {query.requirement_id for query in resolver.queries}
    assert {
        spec.metadata["capability_binding"]["requirement_id"] for spec in report.specs
    } == query_ids
    assert {spec.metadata["capability_binding"]["construct_ref"] for spec in report.specs} == {
        "construct:labor.shared_indicator"
    }

    singleton_report = DataRequirementCompiler(
        capability_resolver=_RecordingCapabilityResolver(),
        scenario_family_construct_rows=(
            {
                "scenario_family": "shared_source_family",
                "construct": "labor.shared_indicator",
                "producer_ref": "rule://labor/shared-indicator",
            },
        ),
    ).compile_for_claim_ledger(
        run_id="ec01-single-binding-id",
        scenario_id="ec01-single-binding-id",
        facet_snapshots=(),
        claim_ledger={
            "claims": [
                {
                    "claim_id": "claim:local-indicator",
                    "claim_family": "implementation",
                    "claim_type": "implementation",
                    "claim_use": "decision_support",
                    "text": "Claim-specific indicator use.",
                    "metadata": {"required_constructs": ["labor.shared_indicator"]},
                }
            ]
        },
    )
    (singleton_spec,) = singleton_report.specs
    legacy_identity = "ec01-single-binding-id:claim:local-indicator:shared_source_family"
    legacy_digest = hashlib.sha256(legacy_identity.encode()).hexdigest()[:12]
    assert singleton_spec.requirement_id == (
        f"data-requirement:ec01-single-binding-id:claim:local-indicator:"
        f"shared_source_family:{legacy_digest}"
    )


def test_world_slot_join_preserves_source_alternatives_inside_one_spec() -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    original = RequirementToCapabilityResolver.governed_fixture()
    source = next(
        row for row in original.capabilities if row.construct_id == "labor.unemployment_rate"
    )
    (asset,) = source.source_assets
    alternate = source.model_copy(
        update={
            "capability_id": source.capability_id + ":alternative",
            "source_assets": (asset.model_copy(update={"ref": asset.ref + "?alternative"}),),
        }
    )
    resolver = RequirementToCapabilityResolver(
        capabilities=(source, alternate), capability_index_ref=original.capability_index_ref
    )
    scenario = _declared_source_scenario("labor.unemployment_rate", "total_labor_force")
    scenario["expected_evidence_contract"] = {
        "admissible_data_source_families": ["global.unemployment_rate"]
    }
    report = DataRequirementCompiler(capability_resolver=resolver).compile_for_scenario(scenario)
    assert len(report.specs) == 1
    matches = compiler_module.compiled_requirements_for_world_slot(
        world_slot="global.unemployment_rate",
        specs=report.specs,
        capability_resolutions=report.capability_requirement_resolutions,
    )
    assert len(matches) == 1
    (resolution,) = report.capability_requirement_resolutions
    assert {
        candidate.capability_ref for candidate in resolution.candidate_discovery.candidates
    } == {source.capability_id, alternate.capability_id}
    assert resolver.resolve(resolution.query).satisfies_claim_evidence is False


def test_world_slot_join_preserves_valid_optional_fetch_profile() -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    original = RequirementToCapabilityResolver.governed_fixture()
    source = next(row for row in original.capabilities if row.construct_id == "economic.gdp")
    (asset,) = source.source_assets
    metadata = {
        **asset.metadata,
        "catalog_fetch_binding": {**asset.metadata["catalog_fetch_binding"], "profile_id": None},
    }
    source = source.model_copy(
        update={"source_assets": (asset.model_copy(update={"metadata": metadata}),)}
    )
    report = DataRequirementCompiler(
        capability_resolver=RequirementToCapabilityResolver(
            capabilities=(source,), capability_index_ref=original.capability_index_ref
        )
    ).compile_for_scenario(_declared_source_scenario("economic.gdp", "national_economy"))
    matches = compiler_module.compiled_requirements_for_world_slot(
        world_slot="global.gdp",
        specs=report.specs,
        capability_resolutions=report.capability_requirement_resolutions,
    )
    assert len(matches) == 1
    (resolution,) = report.capability_requirement_resolutions
    assert (
        resolution.candidate_discovery.candidates[0].source_assets[0]["metadata"][
            "catalog_fetch_binding"
        ]["profile_id"]
        is None
    )
    assert resolution.candidate_discovery.satisfies_claim_evidence is False


@pytest.mark.parametrize(
    ("source_window", "compatible"),
    [
        ({"time_start": "0000-garbage", "time_end": "9999-garbage"}, False),
        ({"time_start": "2025-01-01", "time_end": "2023-01-01"}, False),
        ({"time_start": "2024-W01-1", "time_end": "2024-12-31"}, True),
    ],
)
def test_world_slot_receiver_reconciles_calendar_scope_after_valid_rehash(
    source_window: dict[str, str],
    compatible: bool,
) -> None:
    from polisyos.data_requirement import CapabilityRequirementResolution
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    report = DataRequirementCompiler(
        capability_resolver=RequirementToCapabilityResolver.governed_fixture()
    ).compile_for_scenario(_declared_source_scenario("economic.gdp", "national_economy"))
    (resolution,) = report.capability_requirement_resolutions
    wire = resolution.model_dump(mode="json")
    (candidate,) = wire["candidate_discovery"]["candidates"]
    candidate["descriptor"]["scope"].update(source_window)
    candidate["content_digest"] = (
        "sha256:"
        + hashlib.sha256(
            json.dumps(
                candidate["descriptor"],
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        ).hexdigest()
    )
    rebound = CapabilityRequirementResolution.model_validate(wire)
    matches = compiler_module.compiled_requirements_for_world_slot(
        world_slot="global.gdp", specs=report.specs, capability_resolutions=(rebound,)
    )
    assert bool(matches) is compatible
    assert rebound.candidate_discovery.satisfies_claim_evidence is False


@pytest.mark.parametrize("group", ["renters", "low_income_renters"])
def test_service_target_reaches_data_compiler_without_inventing_income_rules(group: str) -> None:
    compiler = DataRequirementCompiler()
    profile = UniversalAuthorityProfile(profile_id="service", authority_type=PolicyLayerLevel.LOCAL)
    intent = PolicyGrammarIntent(
        intent_id="service",
        text=f"Provide annual public service to urban {group} with budget funding.",
    )
    basis = compiler.compile_obligation_basis(
        intent=intent,
        authority_profile=profile,
        concept_spine_refs=PolicyGrammarConceptSpineRefs(
            concept_spine_ref="cas://concept-spine/service",
            jurisdiction_spine_ref="cas://jurisdiction/service",
            canonical_concept_refs=("concept://service",),
        ),
        run_id="service",
        generated_at=NOW,
        intent_text=intent.text,
    )
    assert basis.facets and basis.obligation_graph
    assert {row["scope"] for row in basis.facets} == {f"{group}:urban"}
    assert {row.scope for row in basis.obligation_graph.facets} == {f"{group}:urban"}
    report = compiler.compile_for_claim_ledger(
        run_id="service",
        claim_ledger={"claims": []},
        facet_snapshots=basis.facets,
    )
    proposals = report.metadata["candidate_construct_proposals"]
    assert ("housing_rent_burden" in proposals) is (group == "low_income_renters")
    assert not report.specs


@pytest.mark.parametrize(
    "mutation",
    ["strip_identity", "replace_issuer", "replace_scope", "replace_rule", "replace_schema"],
)
def test_obligation_basis_checks_projected_facets_against_its_source_case(
    mutation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.obligation_graph import ObligationGraphCompileError

    def corrupt_bridge(case):
        rows = facet_snapshots_for_obligation_graph(case)
        for row in rows:
            if mutation == "strip_identity":
                row["metadata"] = {}
                row["facet_id"] = f"legacy:{row['facet_type']}"
            elif mutation == "replace_issuer":
                row["authority_profile"] = "substituted"
            elif mutation == "replace_schema":
                row["metadata"]["grammar_case_schema_version"] = "unrelated.v100"
            elif mutation == "replace_rule":
                row["metadata"]["derivation_rule_ref"] = "unrelated-rule"
            else:
                row["scope"] = "children:urban"
                if row["facet_type"] == "geography_predicate":
                    row["value"] = "urban"
        return rows

    monkeypatch.setattr(compiler_module, "facet_snapshots_for_obligation_graph", corrupt_bridge)
    intent = PolicyGrammarIntent(
        intent_id="readback",
        text="Deliver an annual public service to rural children with budget funding.",
    )
    with pytest.raises(ObligationGraphCompileError, match="grammar_facet_source_mismatch"):
        DataRequirementCompiler().compile_obligation_basis(
            intent=intent,
            authority_profile=UniversalAuthorityProfile(
                profile_id="declared",
                authority_type=PolicyLayerLevel.LOCAL,
            ),
            concept_spine_refs=PolicyGrammarConceptSpineRefs(
                concept_spine_ref="cas://concept-spine/service",
                jurisdiction_spine_ref="cas://jurisdiction/service",
                canonical_concept_refs=("concept://service",),
            ),
            run_id="service",
            generated_at=NOW,
            intent_text=intent.text,
        )


@pytest.mark.parametrize(
    "mutation",
    ["drop", "substitute", "relabel", "strip_all", "remove_catalog_row", "unmatched_owner"],
)
def test_obligation_selection_must_match_the_full_governed_catalog(
    mutation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.obligation_rules import ObligationRuleGovernanceError

    intent = PolicyGrammarIntent(
        intent_id="catalog-scope",
        text="Create a national concessional credit programme for MSMEs in 2026.",
        domain=ProblemDomain.FISCAL,
    )
    compiler = DataRequirementCompiler()

    def compile_credit():
        return compiler.compile_obligation_basis(
            intent=intent,
            authority_profile=UniversalAuthorityProfile(
                profile_id="scope", authority_type=PolicyLayerLevel.LOCAL
            ),
            concept_spine_refs=PolicyGrammarConceptSpineRefs(
                concept_spine_ref="cas://concept-spine/credit",
                jurisdiction_spine_ref="cas://jurisdiction/credit",
                canonical_concept_refs=("concept://credit",),
            ),
            run_id="catalog-scope",
            generated_at=NOW,
            intent_text=intent.text,
        )

    original = compile_credit()
    graph = original.obligation_graph
    assert graph is not None and original.rule_catalog is not None
    selected = compiler_module.select_governed_rules(original.rule_catalog)
    target = next(
        rule
        for rule in selected
        if any(row.candidate_id == f"rule:{rule.rule_id}" for row in graph.candidate_ledger)
    )
    others = tuple(rule for rule in selected if rule != target)
    if mutation == "unmatched_owner":
        unmatched = next(
            rule
            for rule in selected
            if all(row.candidate_id != f"rule:{rule.rule_id}" for row in graph.candidate_ledger)
        )
        changed_rules = tuple(
            rule.model_copy(update={"owner": "other"}) if rule == unmatched else rule
            for rule in selected
        )
        changed_catalog = original.rule_catalog.model_copy(update={"rules": changed_rules})
        monkeypatch.setattr(
            compiler_module, "build_seed_obligation_rule_catalog", lambda: changed_catalog
        )
        changed_graph = compile_credit().obligation_graph
        assert changed_graph is not None
        assert changed_graph.candidate_ledger == graph.candidate_ledger

        def audit(obligations):
            return DataRequirementCompiler(
                capability_resolver=_fake_resolver()
            ).compile_for_claim_ledger(
                run_id="catalog-scope",
                claim_ledger={"claims": []},
                facet_snapshots=original.facets,
                obligation_graph=obligations,
            )

        before, after = audit(graph), audit(changed_graph)
        assert before.input_content_hash != after.input_content_hash
        assert unmatched.rule_id in changed_graph.telemetry["unmatched_governed_rule_ids"]
        return
    if mutation == "remove_catalog_row":
        altered = original.rule_catalog.model_copy(update={"rules": others})
        monkeypatch.setattr(compiler_module, "build_seed_obligation_rule_catalog", lambda: altered)
    else:
        changed = {
            "drop": others,
            "strip_all": (),
            "substitute": (*others, others[0]),
            "relabel": (*others, target.model_copy(update={"owner": "other"})),
        }[mutation]
        monkeypatch.setattr(compiler_module, "select_governed_rules", lambda catalog: changed)
    with pytest.raises(ObligationRuleGovernanceError, match="catalog"):
        compile_credit()


def test_budget_cannot_hide_a_new_mandatory_rule_from_the_data_audit() -> None:
    case, facets, _, ledger = _compiled_msme_credit_case()
    catalog = build_seed_obligation_rule_catalog()

    def graph_for(rules):
        return compile_obligation_graph(
            run_id="run-msme-credit",
            facets=facets,
            source_case=case,
            governed_rules=rules,
            complexity_budget=ComplexityBudget(max_frontier_items=1),
            generated_at=NOW,
        )

    # Use the actual governed priority ordering. Start with its first winner
    # and then add one applicable mandatory rule outside the same budget.
    full = graph_for(catalog.rules)
    first = full.candidate_frontier[0].candidate_refs[0]
    by_id = {f"rule:{rule.rule_id}": rule for rule in catalog.rules}
    other = next(
        rule_ref
        for item in full.unselected_mandatory
        for rule_ref in item.candidate_refs
        if rule_ref != first
    )
    before = graph_for((by_id[first],))
    after = graph_for((by_id[first], by_id[other]))
    assert before.candidate_frontier == after.candidate_frontier
    before_unselected_ids = {item.bundle_id for item in before.unselected_mandatory}
    added_mandatory = next(
        item for item in after.unselected_mandatory if other in item.candidate_refs
    )
    assert added_mandatory.bundle_id not in before_unselected_ids

    def summarize(graph):
        report = DataRequirementCompiler(
            capability_resolver=_fake_resolver()
        ).compile_for_claim_ledger(
            run_id="run-msme-credit",
            scenario_id="ukraine_msme_wartime_credit_support",
            claim_ledger=ledger,
            facet_snapshots=facets,
            obligation_graph=graph,
        )
        return data_requirement_compilation_audit_surface(report.model_dump_json())

    one, two = summarize(before), summarize(after)
    assert one["specs"] == two["specs"]
    assert one["input_content_hash"] != two["input_content_hash"]
    coverage = two["metadata"]["obligation_selection"]
    assert coverage["source_basis_status"] == "not_established"
    assert coverage["unselected_mandatory_ids"] is None
    assert added_mandatory.bundle_id in coverage["candidate_unselected_ids"]
    assert "obligation_facet_source_not_established" in coverage["issues"]
    assert "candidate_obligations_not_admitted" in coverage["issues"]
    assert summarize(after.model_dump(mode="json")) == two
    with pytest.raises(ValidationError, match="candidate_source_deferred_partition_incomplete"):
        summarize(after.model_copy(update={"deferred_or_rejected": ()}))
    empty = summarize(graph_for(()))
    assert "no_matched_obligations" in empty["metadata"]["obligation_selection"]["issues"]
