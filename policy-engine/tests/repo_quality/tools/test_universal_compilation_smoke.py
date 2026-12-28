from __future__ import annotations

# ruff: noqa: S101
from datetime import UTC, datetime
from typing import Any

from polisyos.core.contracts.runtime import UniversalAuthorityProfile, UniversalPolicyDesignCase
from polisyos.data_requirement import DataRequirementCompiler
from polisyos.ir.governance.policy_composition import PolicyLayerLevel
from polisyos.ir.governance.problem_frame import ProblemDomain
from polisyos.obligation_graph import (
    ComplexityBudget,
    ObligationGraph,
    compile_obligation_graph,
)
from polisyos.obligation_rules import build_seed_obligation_rule_catalog
from polisyos.policy_grammar import (
    PolicyGrammarCompiler,
    PolicyGrammarConceptSpineRefs,
    PolicyGrammarIntent,
    facet_snapshots_for_obligation_graph,
)
from polisyos.runtime.quality.candidate_firewall import candidate_firewall_issues_for_payload
from polisyos.runtime.quality.hypothesis_ledger import HypothesisLedger
from polisyos.scientist.policy_design.critic_ensemble import MultiCriticEnsemble
from polisyos.scientist.policy_design.formulator import LLMFormulator, LLMFormulatorInput

NOW = datetime(2026, 5, 23, 12, 0, tzinfo=UTC)


INTENTS: tuple[tuple[str, str, ProblemDomain], ...] = (
    (
        "msme_credit",
        (
            "Create a concessional credit guarantee programme for displaced MSMEs in "
            "northern regions in 2026, funded by budget appropriation and delivered "
            "through partner banks to preserve employment."
        ),
        ProblemDomain.FISCAL,
    ),
    (
        "health_intervention",
        (
            "Phase a mobile clinic vaccination service for rural children during 2026 "
            "with public-service delivery, budget funding, and monitoring for coverage."
        ),
        ProblemDomain.HEALTHCARE,
    ),
    (
        "housing_subsidy",
        (
            "Provide a means-tested housing voucher subsidy for low-income renters in "
            "Kyiv oblast through municipal service centres, with annual appropriations."
        ),
        ProblemDomain.SOCIAL,
    ),
)


def test_i7_universal_compilation_smoke_for_three_policy_intents() -> None:
    catalog = build_seed_obligation_rule_catalog()

    for intent_id, text, domain in INTENTS:
        case = PolicyGrammarCompiler().compile(
            intent=PolicyGrammarIntent(intent_id=intent_id, text=text, domain=domain),
            authority_profile=UniversalAuthorityProfile(
                profile_id=f"authority_profile.{intent_id}",
                authority_type=PolicyLayerLevel.LOCAL,
            ),
            concept_spine_refs=_concept_refs(intent_id),
        )
        assert case.facets is not None, case.blockers

        graph = compile_obligation_graph(
            run_id=f"run-{intent_id}",
            facets=facet_snapshots_for_obligation_graph(case),
            governed_rules=catalog.rules,
            complexity_budget=ComplexityBudget(max_frontier_items=12),
            generated_at=NOW,
        )
        assert graph.candidate_ledger
        assert graph.bundle_ledger
        assert graph.schema_version == "policyos.obligation_graph.v2"
        assert graph.source_basis_status == "not_established"
        assert graph.blocking_frontier == ()
        assert graph.candidate_frontier
        candidate_ids = {bundle.bundle_id for bundle in graph.candidate_frontier}
        assert len(candidate_ids) <= graph.complexity_budget.max_frontier_items
        assert candidate_ids <= {bundle.bundle_id for bundle in graph.bundle_ledger}
        assert candidate_ids == {
            record.bundle_id
            for record in graph.deferred_or_rejected
            if record.reason == "facet_source_not_established"
        }
        assert "candidate_frontier_selection" in graph.authority_boundary["authoritative_for"]
        assert "obligation_frontier_selection" not in graph.authority_boundary["authoritative_for"]
        assert (
            "closeout_effect_without_verified_facet_source"
            in graph.authority_boundary["may_not_use_for"]
        )

        data_report = DataRequirementCompiler().compile_for_claim_ledger(
            run_id=f"run-{intent_id}",
            claim_ledger={"claims": ()},
            facet_snapshots=_claim_facets(case),
            obligation_graph=graph,
            authority_profile_refs=(case.authority_profile.profile_id,),
        )
        assert not data_report.specs
        selection = data_report.metadata["obligation_selection"]
        assert selection["source_basis_status"] == "not_established"
        assert "obligation_facet_source_not_established" in selection["issues"]
        assert selection["candidate_frontier_count"] == len(graph.candidate_frontier)

        formulator_input = LLMFormulatorInput(
            run_id=f"run-{intent_id}",
            intent=text,
            facets={facet["facet_type"]: facet["value"] for facet in _claim_facets(case)},
            obligations=_candidate_obligation_inputs(graph),
            claim_decomposition=(),
            authority_profile_ref=case.authority_profile.profile_id,
            concept_spine_refs=(case.concept_spine_ref,),
            source_refs=(case.case_id, graph.graph_id),
            metadata={
                "w6c_source_basis_status": graph.source_basis_status,
                "w6c_candidate_frontier_ref": graph.evidence_ref,
            },
        )
        formulator_output = LLMFormulator().formulate(formulator_input)
        critic_report = MultiCriticEnsemble.default().evaluate(
            formulator_input,
            candidates=formulator_output.candidates,
        )
        critic_entries = [
            verdict.proposed_candidate.to_ledger_entry()
            for verdict in critic_report.verdicts
            if verdict.proposed_candidate is not None
        ]
        runtime_ledger = HypothesisLedger.model_validate(
            {
                "run_id": f"run-{intent_id}",
                "job_id": f"job-{intent_id}",
                "entries": [
                    *[
                        entry.model_dump(mode="json", exclude_none=True)
                        for entry in formulator_output.ledger_entries
                    ],
                    *[entry.model_dump(mode="json", exclude_none=True) for entry in critic_entries],
                ],
            }
        )

        assert runtime_ledger.summary["candidate_unverified_count"] >= 1
        assert all(
            candidate.admission_state == "candidate_unverified"
            and not candidate.authority_envelope.authoritative_for
            and "closeout" in candidate.authority_envelope.may_not_use_for
            for candidate in formulator_output.candidates
        )
        assert critic_report.diversity.basis_count == 8
        issues = candidate_firewall_issues_for_payload(
            {"selected_norm_refs": [runtime_ledger.entries[0].candidate_ref]},
            hypothesis_ledger=runtime_ledger,
            authority_slots=("legal_authority",),
            surface="claim_registry",
        )
        assert {issue["code"] for issue in issues} == {"candidate_firewall_candidate_unverified"}


def _concept_refs(intent_id: str) -> PolicyGrammarConceptSpineRefs:
    return PolicyGrammarConceptSpineRefs(
        concept_spine_ref=f"cas://concept-spine/{intent_id}",
        jurisdiction_spine_ref=f"cas://jurisdiction-spine/{intent_id}",
        canonical_concept_refs=(f"concept:{intent_id}:policy",),
    )


def _claim_facets(case: UniversalPolicyDesignCase) -> list[dict[str, Any]]:
    return [
        {
            "facet_id": snapshot["facet_id"],
            "facet_type": snapshot["facet_type"],
            "value": snapshot["value"],
            "concept_spine_refs": [snapshot["concept_ref"]],
            "authority_profile_refs": [snapshot["authority_profile"]],
        }
        for snapshot in facet_snapshots_for_obligation_graph(case)
    ]


def _candidate_obligation_inputs(graph: ObligationGraph) -> list[dict[str, Any]]:
    """Expose graph proposals to the LLM candidate channel without claim promotion."""
    return [
        {
            "candidate_id": bundle.bundle_id,
            "description": (
                "Unverified obligation proposal; source basis not established: "
                f"{bundle.canonical_obligation_text}"
            ),
            "source_ref": graph.evidence_ref,
            "lineage_refs": bundle.lineage_refs,
            "source_class": "deterministic_producer",
            "metadata": {"source_basis_status": graph.source_basis_status},
        }
        for bundle in graph.candidate_frontier
    ]
