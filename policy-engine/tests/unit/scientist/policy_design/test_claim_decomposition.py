from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.ir.observation import IdentificationMode
from polisyos.scientist.evidence.claims.export import (
    ClaimExportAudience,
    _format_resolved_claim_ledger,
)
from polisyos.scientist.evidence.claims.head_index import ClaimBridgePendingProjection
from polisyos.scientist.evidence.claims.ledger import _load_claim_ledger, _persist_claim_ledger
from polisyos.scientist.evidence.claims.models import (
    AlternativeRejectionReason,
    AlternativeStatus,
    BaselineType,
    ClaimFamily,
    ClaimPublishability,
    ClaimRecord,
    ClaimSourceClass,
    ClaimSupportStatus,
    ClaimType,
    ClaimUse,
)
from polisyos.scientist.methods.search.readiness import DecisionReadiness
from polisyos.scientist.policy_design.claim_decomposition import (
    ClaimDecompositionCompiler,
    ClaimDecompositionEffectBinding,
    ClaimDecompositionFacet,
    ClaimDecompositionInput,
    ClaimDecompositionNamedAlternative,
    ClaimDecompositionObligation,
    compile_participation_requirements_from_claim_ledger,
)

if TYPE_CHECKING:
    from pathlib import Path


def _msme_compilation_input() -> ClaimDecompositionInput:
    return ClaimDecompositionInput(
        run_id="run_w6d_msme",
        intent=(
            "Design an MSME credit guarantee that improves credit access without hiding "
            "fiscal risk."
        ),
        facets=[
            ClaimDecompositionFacet(
                facet_id="facet_instrument",
                facet_type="instrument_type",
                value="credit guarantee",
                concept_spine_refs=["concept.msme_credit_guarantee"],
                authority_profile_refs=["authority.fiscal_delegated"],
            ),
            ClaimDecompositionFacet(
                facet_id="facet_outcome",
                facet_type="outcome_channel",
                value="credit access",
                concept_spine_refs=["concept.credit_access"],
                authority_profile_refs=["authority.fiscal_delegated"],
            ),
            ClaimDecompositionFacet(
                facet_id="facet_equity",
                facet_type="risk_facet",
                value="underserved firm exclusion",
                concept_spine_refs=["concept.underserved_msme"],
                authority_profile_refs=["authority.fiscal_delegated"],
            ),
            ClaimDecompositionFacet(
                facet_id="facet_shock",
                facet_type="scenario_baseline",
                value="regional banking liquidity shock",
                concept_spine_refs=["concept.liquidity_shock"],
                authority_profile_refs=["authority.fiscal_delegated"],
            ),
        ],
        obligations=[
            ClaimDecompositionObligation(
                obligation_id="obl_legal",
                family="legal_authority",
                description="Verify delegated fiscal authority and guarantee limits.",
                facet_refs=["facet_instrument"],
                concept_spine_refs=["concept.msme_credit_guarantee"],
                authority_profile_refs=["authority.fiscal_delegated"],
                source_class=ClaimSourceClass.GOVERNED_RULE,
            ),
            ClaimDecompositionObligation(
                obligation_id="obl_participation",
                family="participation",
                description="Affected MSMEs and lenders must be represented before legitimacy use.",
                facet_refs=["facet_equity"],
                concept_spine_refs=["concept.underserved_msme"],
                authority_profile_refs=["authority.public_consultation"],
                source_class=ClaimSourceClass.GOVERNED_RULE,
            ),
            ClaimDecompositionObligation(
                obligation_id="obl_delivery",
                family="implementation",
                description="Confirm bank delivery channel feasibility and monitoring burden.",
                facet_refs=["facet_instrument", "facet_shock"],
                concept_spine_refs=["concept.bank_delivery"],
                authority_profile_refs=["authority.fiscal_delegated"],
                source_class=ClaimSourceClass.DETERMINISTIC_CRITIC,
            ),
        ],
        named_alternatives=[
            ClaimDecompositionNamedAlternative(
                alternative_id="alt_direct_grants",
                label="Direct MSME grants",
                description="Provide direct grants instead of loan guarantees.",
            ),
            ClaimDecompositionNamedAlternative(
                alternative_id="alt_bank_liquidity_line",
                label="Bank liquidity line",
                description="Provide liquidity to banks without MSME targeting.",
                status=AlternativeStatus.REJECTED,
                rejected_reasons=[AlternativeRejectionReason.VALUE_CHOICE],
            ),
        ],
    )


def test_compiler_emits_claim_families_baseline_alternative_seeds_and_method_preconditions(
    tmp_path: Path,
) -> None:
    ledger = ClaimDecompositionCompiler().compile(_msme_compilation_input())

    families = {assignment.claim_family for assignment in ledger.family_assignments}
    baseline_types = {record.baseline_type for record in ledger.baseline_records}
    alternative_ids = {record.alternative_id for record in ledger.alternative_records}
    superiority_claims = [
        claim for claim in ledger.claims if claim.claim_use is ClaimUse.SUPERIORITY
    ]

    assert {
        ClaimFamily.CAUSAL,
        ClaimFamily.DISTRIBUTIONAL,
        ClaimFamily.LEGITIMACY,
        ClaimFamily.ACCEPTABILITY,
        ClaimFamily.IMPLEMENTATION_FEASIBILITY,
    }.issubset(families)
    assert {
        BaselineType.NO_ACTION,
        BaselineType.STATUS_QUO,
        BaselineType.BUSINESS_AS_USUAL,
        BaselineType.NAMED_ALTERNATIVE,
        BaselineType.FRAGILITY_SCENARIO,
    }.issubset(baseline_types)
    assert alternative_ids == {"alt_direct_grants", "alt_bank_liquidity_line"}
    assert superiority_claims
    assert all(claim.baseline_refs for claim in superiority_claims)
    assert all(claim.alternative_refs for claim in superiority_claims)
    assert any(
        precondition.method_need == "causal_identification"
        for claim in ledger.claims
        for precondition in claim.method_need_preconditions
    )
    assert all(claim.claim_use is not None for claim in ledger.claims)
    assert all(claim.facet_refs for claim in ledger.claims)
    assert all(claim.concept_spine_refs for claim in ledger.claims)
    assert all(claim.authority_profile_refs for claim in ledger.claims)

    store = FileSystemCAS(tmp_path)
    ref = _persist_claim_ledger(store, ledger)
    loaded = _load_claim_ledger(store, ref)
    exported = _format_resolved_claim_ledger(
        loaded,
        audience=ClaimExportAudience.MACHINE,
        pending_projection=ClaimBridgePendingProjection(
            completed_batch_denominator_established=True,
        ),
    )

    assert loaded.baseline_records == ledger.baseline_records
    assert loaded.alternative_records == ledger.alternative_records
    assert exported.metadata["baseline_record_count"] == len(ledger.baseline_records)
    assert exported.metadata["alternative_record_count"] == len(ledger.alternative_records)
    assert any(claim.claim_use == ClaimUse.SUPERIORITY.value for claim in exported.claims)


def test_superiority_claim_requires_baseline_and_named_alternative_refs() -> None:
    with pytest.raises(ValidationError, match="superiority claims require"):
        ClaimRecord(
            claim_id="claim_superiority_without_comparator",
            run_id="run_w6d",
            claim_type=ClaimType.WELFARE,
            text="The selected option is superior.",
            support_status=ClaimSupportStatus.UNSUPPORTED,
            publishability=ClaimPublishability.DRAFT,
            readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
            claim_family=ClaimFamily.WELFARE,
            claim_use=ClaimUse.SUPERIORITY,
            facet_refs=["facet_outcome"],
            obligation_refs=["obl_compare"],
            concept_spine_refs=["concept.welfare"],
            authority_profile_refs=["authority.fiscal_delegated"],
        )


def test_global_obligations_do_not_borrow_scope_from_a_compound() -> None:
    from polisyos.data_requirement import (
        DataRequirementCompiler,
        PolicyGrammarConceptSpineRefs,
        PolicyGrammarIntent,
        UniversalAuthorityProfile,
    )
    from polisyos.ir.governance import PolicyLayerLevel, PolicySpec
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver
    from polisyos.runtime.quality.workspace.foundry_consumption import (
        _claim_decomposition_input_from_selected_graph,
    )
    from tests._helpers import generic_n4_served_replay as replay

    recording = next(
        entry
        for entry in replay.n4_contract._load_recordings(replay.REPO_ROOT)
        if entry.get("design_problem_id") == replay._RECORDING_ID
    )
    problem = replay._current_compiler_problem(recording)
    scoped = replay._two_child_recording(
        recording,
        outcome_variable=problem.outcome_of_interest.target_variable,
        declared_component_scopes=True,
    )
    formalizer = json.loads(scoped["responses"][8]["raw_response"])
    run_id = "dc01_compound_scope"
    intent = PolicyGrammarIntent.from_problem_policy(
        intent_id=run_id,
        problem_frame=problem.to_ir_problem_frame(),
        policy_spec=PolicySpec.model_validate(formalizer["policy_spec"]),
    )
    profile = UniversalAuthorityProfile(
        profile_id="dc01_compilation_only", authority_type=PolicyLayerLevel.FEDERAL
    )
    refs = PolicyGrammarConceptSpineRefs(
        concept_spine_ref="concept-spine://dc01",
        jurisdiction_spine_ref="jurisdiction-spine://dc01",
        canonical_concept_refs=("concept://dc01-compound",),
    )
    requirement_compiler = DataRequirementCompiler(
        capability_resolver=RequirementToCapabilityResolver.governed_fixture(replay.REPO_ROOT)
    )
    basis = requirement_compiler.compile_obligation_basis(
        intent=intent,
        authority_profile=profile,
        concept_spine_refs=refs,
        run_id=run_id,
        generated_at=datetime(2026, 12, 1, tzinfo=UTC),
        intent_text=problem.problem_statement,
    )
    assert basis.facets is not None and basis.obligation_graph is not None
    payload = _claim_decomposition_input_from_selected_graph(
        run_id=run_id,
        intent=problem.problem_statement,
        graph=basis.obligation_graph,
        concept_spine_refs=refs.canonical_concept_refs,
        authority_profile_refs=(profile.profile_id,),
    )
    assert isinstance(payload, ClaimDecompositionInput) and len(payload.facets) == 22
    global_refs = {
        obligation.obligation_id for obligation in payload.obligations if not obligation.facet_refs
    }
    assert len(global_refs) == 21

    ledger = ClaimDecompositionCompiler().compile(payload)
    global_sources = {f"claim_decomposition.obligation.{ref}" for ref in global_refs}
    global_claims = [
        claim for claim in ledger.claims if claim.metadata["source_label"] in global_sources
    ]
    assert {claim.obligation_refs[0] for claim in global_claims} == global_refs
    assert all(not claim.facet_refs for claim in global_claims)
    assert all(claim.claim_use is ClaimUse.CONTEXT_ONLY for claim in global_claims)
    assert all(claim.publishability is ClaimPublishability.BLOCKED for claim in global_claims)
    assert all(
        "obligation_scope_not_established" in claim.blocked_reasons for claim in global_claims
    )

    report = requirement_compiler.compile_for_claim_ledger(
        run_id=run_id,
        scenario_id=run_id,
        claim_ledger=ledger,
        facet_snapshots=basis.facets,
        obligation_graph=basis.obligation_graph,
    )
    queries = report.capability_requirement_resolutions
    assert queries is not None
    assert {query.query.population_filter["type"] for query in queries} == {"workers"}
    assert {query.query.geography for query in queries} == {"rural", "municipal"}
    tax_constructs = {"tax_debt", "regulatory_compliance_rate"}
    assert tax_constructs <= {
        query.query.construct for query in queries if query.query.geography == "rural"
    }
    assert not tax_constructs.intersection(
        query.query.construct for query in queries if query.query.geography == "municipal"
    )


@pytest.mark.parametrize("componentized", [False, True], ids=("legacy", "global-with-component"))
def test_unlinked_obligation_can_use_declared_global_facets(componentized: bool) -> None:
    payload = ClaimDecompositionInput(
        run_id="dc01_declared_global_scope",
        intent="Retain the global authority obligation.",
        facets=[
            ClaimDecompositionFacet(
                facet_id="global_jurisdiction",
                facet_type="geography_predicate",
                value="national",
                concept_spine_refs=["concept.global-regulation"],
                authority_profile_refs=["authority.global"],
            ),
            ClaimDecompositionFacet(
                facet_id="local_population",
                facet_type="population_predicate",
                value="workers",
                concept_spine_refs=["concept.local-workforce"],
                authority_profile_refs=["authority.local"],
                metadata={"component_id": "local-delivery"} if componentized else {},
            ),
        ],
        obligations=[
            ClaimDecompositionObligation(
                obligation_id="authority-profile-bound",
                family="legal",
                description="The jurisdiction's authority declaration must be verified.",
                source_class=ClaimSourceClass.GOVERNED_RULE,
            )
        ],
    )
    ledger = ClaimDecompositionCompiler().compile(payload)
    (claim,) = tuple(
        record
        for record in ledger.claims
        if record.metadata["source_label"]
        == "claim_decomposition.obligation.authority-profile-bound"
    )
    assert claim.claim_family is ClaimFamily.LEGITIMACY
    assert claim.publishability is ClaimPublishability.DRAFT
    assert claim.support_status is ClaimSupportStatus.UNSUPPORTED
    assert claim.obligation_refs == ["authority-profile-bound"]
    assert claim.decomposition_source_class is ClaimSourceClass.GOVERNED_RULE
    assert claim.facet_refs == (
        ["global_jurisdiction"] if componentized else ["global_jurisdiction", "local_population"]
    )
    assert claim.authority_profile_refs == (
        ["authority.global"] if componentized else ["authority.global", "authority.local"]
    )


def test_component_effect_is_bound_to_world_node_without_granting_authority() -> None:
    payload = ClaimDecompositionInput(
        run_id="dc01_effect_binding",
        intent="Test one local action effect against its world node.",
        facets=[
            ClaimDecompositionFacet(
                facet_id="facet_component_effect",
                facet_type="outcome_channel",
                value="reduced waiting time",
                component_id="queue-relief",
                effect_bindings=[
                    ClaimDecompositionEffectBinding(
                        action_ref="action://queue-relief/priority-window",
                        claimed_effect_ref="effect://waiting-time/reduced",
                        world_node_ref="world://service/queue-wait-time",
                        unit_ref="unit://days",
                        period_ref="time://week-4",
                    )
                ],
                source_class=ClaimSourceClass.LLM_CANDIDATE,
            )
        ],
        obligations=[
            ClaimDecompositionObligation(
                obligation_id="obligation_component_effect",
                family="causal_effect",
                description="Check the candidate component effect.",
                facet_refs=["facet_component_effect"],
                source_class=ClaimSourceClass.LLM_CANDIDATE,
            )
        ],
    )

    ledger = ClaimDecompositionCompiler().compile(payload)
    claims = [claim for claim in ledger.claims if "facet_component_effect" in claim.facet_refs]

    assert claims
    for claim in claims:
        assert claim.claim_use is ClaimUse.CONTEXT_ONLY
        assert claim.publishability is ClaimPublishability.BLOCKED
        context = next(
            row
            for row in claim.metadata["source_facet_contexts"]
            if row["facet_ref"] == "facet_component_effect"
        )
        assert context["component_id"] == "queue-relief"
        assert context["effect_bindings"] == [
            {
                "action_ref": "action://queue-relief/priority-window",
                "claimed_effect_ref": "effect://waiting-time/reduced",
                "world_node_ref": "world://service/queue-wait-time",
                "unit_ref": "unit://days",
                "period_ref": "time://week-4",
            }
        ]


def test_component_effect_binding_rejects_missing_or_conflicting_component_identity() -> None:
    binding = ClaimDecompositionEffectBinding(
        action_ref="action://resource/allocate",
        claimed_effect_ref="effect://resource/capacity",
        world_node_ref="world://resource/capacity",
    )

    with pytest.raises(
        ValidationError, match="claim_decomposition_effect_binding_component_required"
    ):
        ClaimDecompositionFacet(
            facet_id="facet_unscoped_effect",
            facet_type="causal_effect",
            value="capacity",
            effect_bindings=[binding],
        )
    with pytest.raises(ValidationError, match="claim_decomposition_component_id_conflict"):
        ClaimDecompositionFacet(
            facet_id="facet_conflicting_component",
            facet_type="causal_effect",
            value="capacity",
            component_id="typed-component",
            effect_bindings=[binding],
            metadata={"component_id": "legacy-component"},
        )


def test_llm_candidate_obligation_is_downgraded_to_context_only_not_authority() -> None:
    payload = ClaimDecompositionInput(
        run_id="run_w6d_laundering",
        intent="Approve an emergency housing subsidy because an LLM says residents support it.",
        facets=[
            ClaimDecompositionFacet(
                facet_id="facet_housing",
                facet_type="delivery_channel",
                value="housing subsidy",
                concept_spine_refs=["concept.housing_subsidy"],
                authority_profile_refs=["authority.housing"],
            )
        ],
        obligations=[
            ClaimDecompositionObligation(
                obligation_id="obl_llm_support",
                family="participation_legitimacy",
                description="Residents strongly support the subsidy.",
                facet_refs=["facet_housing"],
                concept_spine_refs=["concept.resident_support"],
                authority_profile_refs=["authority.housing"],
                source_class=ClaimSourceClass.LLM_CANDIDATE,
            )
        ],
    )

    ledger = ClaimDecompositionCompiler().compile(payload)

    laundering_claims = [
        claim for claim in ledger.claims if "Residents strongly support" in claim.text
    ]
    assert laundering_claims
    assert all(claim.claim_family is ClaimFamily.CONTEXT_ONLY for claim in laundering_claims)
    assert all(claim.claim_use is ClaimUse.CONTEXT_ONLY for claim in laundering_claims)
    assert all(
        claim.decomposition_source_class is ClaimSourceClass.LLM_CANDIDATE
        for claim in laundering_claims
    )
    assert all(
        "candidate_source_not_authority" in claim.blocked_reasons for claim in laundering_claims
    )
    assert not any(
        claim.claim_use is ClaimUse.PARTICIPATION_LEGITIMACY
        and claim.decomposition_source_class is ClaimSourceClass.LLM_CANDIDATE
        for claim in ledger.claims
    )


def test_explicit_method_facet_is_bound_to_linked_causal_claim_preconditions() -> None:
    payload = ClaimDecompositionInput(
        run_id="run_w6d_method_binding",
        intent="Estimate the causal effect under partial identification.",
        facets=[
            ClaimDecompositionFacet(
                facet_id="facet_effect",
                facet_type="outcome_channel",
                value="causal effect",
            ),
            ClaimDecompositionFacet(
                facet_id="facet_method",
                facet_type="method_need",
                value="partially_identified",
            ),
        ],
        obligations=[
            ClaimDecompositionObligation(
                obligation_id="obligation_effect",
                family="causal_effect",
                description="Estimate the intervention effect.",
                facet_refs=["facet_effect", "facet_method"],
            )
        ],
    )

    ledger = ClaimDecompositionCompiler().compile(payload)

    causal_claims = [claim for claim in ledger.claims if claim.claim_type is ClaimType.CAUSAL]
    assert len(causal_claims) == 2
    for causal_claim in causal_claims:
        assert "facet_method" in causal_claim.facet_refs
        mode_need = next(
            need
            for need in causal_claim.method_need_preconditions
            if need.method_need == "partially_identified"
        )
        assert mode_need.claim_id == causal_claim.claim_id
        assert mode_need.facet_refs == ["facet_method"]
        assert mode_need.obligation_refs == ["obligation_effect"]
        assert mode_need.metadata["explicit_identification_mode_facets"] == [
            {
                "facet_ref": "facet_method",
                "identification_mode": "partially_identified",
                "identification_mode_origin": "declared_constraint",
                "source_class": "deterministic_compiler",
            }
        ]
    method_claim = next(claim for claim in ledger.claims if claim.facet_refs == ["facet_method"])
    assert method_claim.claim_use is ClaimUse.CONTEXT_ONLY
    assert method_claim.method_need_preconditions == []


def test_unlinked_method_facet_does_not_change_causal_precondition() -> None:
    payload = ClaimDecompositionInput(
        run_id="run_w6d_unlinked_method",
        intent="Estimate a causal effect.",
        facets=[
            ClaimDecompositionFacet(
                facet_id="facet_effect",
                facet_type="outcome_channel",
                value="causal effect",
            ),
            ClaimDecompositionFacet(
                facet_id="facet_method",
                facet_type="method_need",
                value="bounds_only",
            ),
        ],
        obligations=[
            ClaimDecompositionObligation(
                obligation_id="obligation_effect",
                family="causal_effect",
                description="Estimate the intervention effect.",
                facet_refs=["facet_effect"],
            )
        ],
    )

    ledger = ClaimDecompositionCompiler().compile(payload)

    causal_claim = next(claim for claim in ledger.claims if claim.claim_type is ClaimType.CAUSAL)
    assert all(
        "explicit_identification_mode_facets" not in need.metadata
        for need in causal_claim.method_need_preconditions
    )


@pytest.mark.parametrize(
    ("mode", "rule_ref", "origin"),
    [
        (
            IdentificationMode.POINT_IDENTIFIED,
            "policyos.policy_grammar.facet_derivation.v1:method_need:default_point.v1",
            "default_point",
        ),
        (
            IdentificationMode.SEQUENTIAL,
            "policyos.policy_grammar.facet_derivation.v1:method_need:inferred_sequential.v1",
            "inferred_sequential",
        ),
        (
            IdentificationMode.POINT_IDENTIFIED,
            "policyos.policy_grammar.facet_derivation.v1:method_need",
            "not_established",
        ),
    ],
)
def test_nonexplicit_grammar_method_modes_remain_context_not_constraints(
    mode: IdentificationMode,
    rule_ref: str,
    origin: str,
) -> None:
    ledger = ClaimDecompositionCompiler().compile(
        ClaimDecompositionInput(
            run_id=f"run_w6d_{origin}",
            intent="Assess the requested causal policy effect.",
            facets=[
                ClaimDecompositionFacet(
                    facet_id="facet_effect",
                    facet_type="outcome_channel",
                    value="program outcome",
                    metadata={"case_id": "case-mode-origin"},
                ),
                ClaimDecompositionFacet(
                    facet_id="facet_method",
                    facet_type="method_need",
                    value=mode.value,
                    metadata={
                        "case_id": "case-mode-origin",
                        "derivation_rule_ref": rule_ref,
                        "identification_mode_origin": origin,
                    },
                ),
            ],
            obligations=[
                ClaimDecompositionObligation(
                    obligation_id="obligation_effect",
                    family="causal_effect",
                    description="Assess the program outcome.",
                    facet_refs=["facet_effect", "facet_method"],
                )
            ],
        )
    )

    causal_claims = [claim for claim in ledger.claims if claim.claim_type is ClaimType.CAUSAL]
    assert len(causal_claims) == 2
    for claim in causal_claims:
        assert all(
            not need.metadata.get("explicit_identification_mode_facets")
            for need in claim.method_need_preconditions
        )
        mode_context = next(
            row
            for row in claim.metadata["source_facet_contexts"]
            if row["facet_ref"] == "facet_method"
        )
        assert mode_context["metadata"]["identification_mode_origin"] == origin
        assert mode_context["metadata"]["derivation_rule_ref"] == rule_ref


def test_default_point_rule_rejects_a_conflicting_mode_value() -> None:
    payload = ClaimDecompositionInput(
        run_id="run_w6d_default_point_wrong_value",
        intent="Assess a causal effect with bounds.",
        facets=[
            ClaimDecompositionFacet(
                facet_id="facet_effect",
                facet_type="outcome_channel",
                value="causal effect",
                metadata={"case_id": "case_default_wrong_value"},
            ),
            ClaimDecompositionFacet(
                facet_id="facet_method",
                facet_type="method_need",
                value=IdentificationMode.BOUNDS_ONLY.value,
                metadata={
                    "case_id": "case_default_wrong_value",
                    "derivation_rule_ref": (
                        "policyos.policy_grammar.facet_derivation.v1:method_need:default_point.v1"
                    ),
                    "identification_mode_origin": "default_point",
                },
            ),
        ],
        obligations=[
            ClaimDecompositionObligation(
                obligation_id="obligation_effect",
                family="causal_effect",
                description="Assess the causal effect.",
                facet_refs=["facet_effect", "facet_method"],
            )
        ],
    )

    with pytest.raises(
        ValueError,
        match="claim_method_identification_mode_origin_value_mismatch",
    ):
        ClaimDecompositionCompiler().compile(payload)


def test_unknown_method_rule_cannot_be_stamped_explicit_by_metadata() -> None:
    payload = ClaimDecompositionInput(
        run_id="run_w6d_unknown_rule_forged_origin",
        intent="Assess a causal effect under bounds-only identification.",
        facets=[
            ClaimDecompositionFacet(
                facet_id="facet_effect",
                facet_type="outcome_channel",
                value="causal effect",
                metadata={"case_id": "case_unknown_rule"},
            ),
            ClaimDecompositionFacet(
                facet_id="facet_method",
                facet_type="method_need",
                value=IdentificationMode.BOUNDS_ONLY.value,
                metadata={
                    "case_id": "case_unknown_rule",
                    "derivation_rule_ref": "policyos.policy_grammar.facet_derivation.v9:method_need:future.v1",
                    "identification_mode_origin": "explicit_policy_spec",
                },
            ),
        ],
        obligations=[
            ClaimDecompositionObligation(
                obligation_id="obligation_effect",
                family="causal_effect",
                description="Assess the causal effect.",
                facet_refs=["facet_effect", "facet_method"],
            )
        ],
    )

    with pytest.raises(ValueError, match="claim_method_identification_mode_origin_mismatch"):
        ClaimDecompositionCompiler().compile(payload)


def test_claim_decomposition_bridges_participation_claims_to_requirements() -> None:
    ledger = ClaimDecompositionCompiler().compile(_msme_compilation_input())

    bundle = compile_participation_requirements_from_claim_ledger(
        ledger,
        authority_level="production",
        population_scope="affected_population",
    )

    assert bundle.requirements
    assert {requirement.claim_id for requirement in bundle.requirements} <= {
        claim.claim_id for claim in ledger.claims
    }
    assert any(
        requirement.claim_use_requested == "qualitative"
        and requirement.claim_purpose == "acceptability"
        for requirement in bundle.requirements
    )
