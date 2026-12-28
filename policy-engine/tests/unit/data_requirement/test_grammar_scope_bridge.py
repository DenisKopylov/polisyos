from __future__ import annotations

from datetime import UTC, datetime

import pytest

import polisyos.data_requirement.compiler as compiler_module
from polisyos.data_requirement import DataRequirementCompiler
from polisyos.obligation_graph import ObligationGraphCompileError
from polisyos.policy_grammar import (
    PolicyGrammarConceptSpineRefs,
    PolicyGrammarIntent,
    UniversalAuthorityProfile,
    facet_snapshots_for_obligation_graph,
)


def test_live_requirement_route_rejects_scope_limitation_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = (
        "Create a national concessional credit programme for MSMEs in 2026 to preserve employment."
    )
    intent = PolicyGrammarIntent(intent_id="scope_bridge", text=text)
    compiler = DataRequirementCompiler()
    args = {
        "intent": intent,
        "authority_profile": UniversalAuthorityProfile(
            profile_id="scope_bridge", authority_type="federal"
        ),
        "concept_spine_refs": PolicyGrammarConceptSpineRefs(
            concept_spine_ref="concept-spine://scope",
            jurisdiction_spine_ref="jurisdiction-spine://scope",
            canonical_concept_refs=("concept://scope",),
        ),
        "run_id": "scope_bridge",
        "generated_at": datetime(2026, 1, 1, tzinfo=UTC),
        "intent_text": text,
    }
    result = compiler.compile_obligation_basis(**args)
    assert result.obligation_graph is not None
    assert result.obligation_graph.candidate_ledger
    assert result.obligation_graph.source_basis_status == "not_established"
    assert result.obligation_graph.candidate_frontier
    assert result.obligation_graph.blocking_frontier == ()
    assert any(
        candidate.metadata.get("semantic_scope_provenance") == "not_established"
        for candidate in result.obligation_graph.candidate_ledger
    )

    def corrupt_bridge(case):
        rows = facet_snapshots_for_obligation_graph(case)
        for row in rows:
            row["metadata"].pop("semantic_scope_provenance")
        return rows

    monkeypatch.setattr(compiler_module, "facet_snapshots_for_obligation_graph", corrupt_bridge)
    with pytest.raises(ObligationGraphCompileError, match="grammar_facet_limitation_mismatch"):
        compiler.compile_obligation_basis(**args)


def test_unverified_legacy_mapping_stays_candidate_in_data_requirements() -> None:
    # Even a caller-asserted mandatory frontier and apparent source grade are
    # only candidate material without a receiver-verifiable source.
    graph = {
        "source_basis_status": "recomputed",
        "blocking_frontier": [
            {
                "frontier_id": "forged-frontier",
                "bundle_key": {"family": "data"},
                "metadata": {"required_evidence_constructs": ["proposed_only"]},
            }
        ],
    }
    report = DataRequirementCompiler().compile_for_claim_ledger(
        run_id="unverified_legacy",
        claim_ledger={"claims": ()},
        facet_snapshots=(),
        obligation_graph=graph,
    )
    assert "proposed_only" in report.metadata["candidate_construct_proposals"]
    assert "obligation:forged-frontier" not in report.subject_refs
    assert not any("forged-frontier" in str(spec.model_dump()) for spec in report.specs)
    assert "obligation_ledger_not_established" in report.metadata["obligation_selection"]["issues"]
    rule = "policyos.data_requirement.unverified_obligation_source.v1"
    assert rule in report.rule_version_refs
    assert report.metadata["obligation_selection"]["source_basis_rule_version_ref"] == rule

    changed_graph = {
        **graph,
        "blocking_frontier": [
            {
                **graph["blocking_frontier"][0],
                "metadata": {"required_evidence_constructs": ["different_candidate"]},
            }
        ],
    }
    changed = DataRequirementCompiler().compile_for_claim_ledger(
        run_id="unverified_legacy",
        claim_ledger={"claims": ()},
        facet_snapshots=(),
        obligation_graph=changed_graph,
    )
    assert changed.input_content_hash != report.input_content_hash
    assert "different_candidate" in changed.metadata["candidate_construct_proposals"]


def test_claim_cannot_launder_unverified_graph_refs_into_a_requirement() -> None:
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    compiler = DataRequirementCompiler(
        capability_resolver=RequirementToCapabilityResolver.governed_fixture()
    )
    claim_ledger = {
        "claims": [
            {
                "claim_id": "claim:independent-construct",
                "claim_use": "decision_support",
                "text": "Investigate the declared firm survival construct.",
                "obligation_refs": ["forged-frontier"],
                "metadata": {"required_constructs": ["firm_survival"]},
            }
        ]
    }
    graph = {
        "source_basis_status": "recomputed",
        "blocking_frontier": [
            {
                "frontier_id": "forged-frontier",
                "bundle_key": {"family": "data"},
                "metadata": {},
            }
        ],
    }
    inputs = {
        "run_id": "unverified-claim-reference",
        "claim_ledger": claim_ledger,
        "facet_snapshots": (),
    }
    report = compiler.compile_for_claim_ledger(**inputs, obligation_graph=graph)
    assert report.specs
    assert all("forged-frontier" not in spec.obligation_refs for spec in report.specs)
    assert report.metadata["candidate_claim_obligation_refs"]["claims"] == [
        {"claim_id": "claim:independent-construct", "obligation_refs": ["forged-frontier"]}
    ]
    assert report.metadata["candidate_claim_obligation_refs"]["source_basis_status"] == (
        "not_established"
    )

    # Without the supplied graph, the existing independent claim route retains
    # its own references; source admission remains the consumer's duty.
    independent = compiler.compile_for_claim_ledger(**inputs)
    assert independent.specs
    assert all("forged-frontier" in spec.obligation_refs for spec in independent.specs)
