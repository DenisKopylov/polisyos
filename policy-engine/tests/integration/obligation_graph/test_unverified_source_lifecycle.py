"""Exercise the W6.C candidate-only lifecycle through real producers and readers."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from polisyos.core.contracts.runtime import UniversalAuthorityProfile
from polisyos.data_requirement import DataRequirementCompiler
from polisyos.ir.governance import PolicyLayerLevel, ProblemDomain
from polisyos.obligation_graph import (
    FacetSnapshot,
    FrontierItem,
    ObligationGraph,
    compile_obligation_graph,
    obligation_graph_audit_surface,
    write_obligation_graph_artifact,
)
from polisyos.obligation_rules import select_governed_rules
from polisyos.policy_grammar import (
    PolicyGrammarCompiler,
    PolicyGrammarConceptSpineRefs,
    PolicyGrammarIntent,
    facet_snapshots_for_obligation_graph,
)

_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
_INTENT = PolicyGrammarIntent(
    intent_id="w6c-unverified-source-lifecycle",
    text="Create a national concessional credit programme for MSMEs in 2026.",
    domain=ProblemDomain.FISCAL,
)
_PROFILE = UniversalAuthorityProfile(
    profile_id="w6c-lifecycle-profile",
    authority_type=PolicyLayerLevel.LOCAL,
)
_CONCEPT_REFS = PolicyGrammarConceptSpineRefs(
    concept_spine_ref="cas://concept-spine/w6c-unverified-source-lifecycle",
    jurisdiction_spine_ref="cas://jurisdiction/w6c-unverified-source-lifecycle",
    canonical_concept_refs=("concept://w6c-unverified-source-lifecycle",),
)


def _compile_basis():
    """Run the production W6.A→W6.B→W6.C bridge with typed inputs."""
    return DataRequirementCompiler().compile_obligation_basis(
        intent=_INTENT,
        authority_profile=_PROFILE,
        concept_spine_refs=_CONCEPT_REFS,
        run_id=_INTENT.intent_id,
        generated_at=_NOW,
        intent_text=_INTENT.text,
    )


def _catalog_inputs(basis) -> tuple[tuple[dict[str, object], ...], tuple[dict[str, object], ...]]:
    """Return the actual projected facets and selected governed catalog rules."""
    assert basis.facets is not None
    assert basis.rule_catalog is not None
    selected = select_governed_rules(basis.rule_catalog)
    basis.rule_catalog.require_complete_selection(selected)
    return basis.facets, tuple(rule.model_dump(mode="json") for rule in selected)


def _assert_candidate_only(graph: ObligationGraph) -> None:
    assert graph.schema_version == "policyos.obligation_graph.v2"
    assert graph.source_basis_status == "not_established"
    assert graph.candidate_ledger
    assert graph.candidate_frontier
    assert graph.blocking_frontier == ()
    candidate_ids = {bundle.bundle_id for bundle in graph.candidate_frontier}
    assert candidate_ids <= {bundle.bundle_id for bundle in graph.bundle_ledger}
    candidate_records = {
        record.bundle_id: record
        for record in graph.deferred_or_rejected
        if record.reason == "facet_source_not_established"
    }
    assert candidate_ids <= candidate_records.keys()


def test_real_data_requirement_consumer_recomputes_grammar_and_persists_candidate_graph(
    tmp_path: Path,
) -> None:
    basis = _compile_basis()
    assert basis.case.status == "compiled"
    assert basis.facets is not None
    assert basis.rule_catalog is not None
    assert basis.obligation_graph is not None

    independently_compiled = PolicyGrammarCompiler().compile(
        intent=_INTENT,
        authority_profile=_PROFILE,
        concept_spine_refs=_CONCEPT_REFS,
    )
    independently_projected = facet_snapshots_for_obligation_graph(independently_compiled)
    assert basis.case == independently_compiled
    assert tuple(basis.facets) == independently_projected
    assert tuple(basis.obligation_graph.facets) == tuple(
        FacetSnapshot.model_validate(row) for row in independently_projected
    )

    graph = basis.obligation_graph
    _assert_candidate_only(graph)
    audit = obligation_graph_audit_surface(graph)
    assert audit["effective_source_basis_status"] == "not_established"
    assert audit["blocking_frontier"] == []
    assert audit["candidate_frontier"]
    assert (
        "obligation_frontier_selection" in audit["effective_authority_boundary"]["may_not_use_for"]
    )
    assert (
        "closeout_effect_without_verified_facet_source"
        in audit["effective_authority_boundary"]["may_not_use_for"]
    )

    artifact_path = write_obligation_graph_artifact(graph, tmp_path)
    reopened = ObligationGraph.model_validate_json(artifact_path.read_text(encoding="utf-8"))
    assert reopened.model_dump(mode="json") == graph.model_dump(mode="json")
    _assert_candidate_only(reopened)
    reopened_audit = obligation_graph_audit_surface(reopened)
    assert reopened_audit["effective_source_basis_status"] == "not_established"
    assert reopened_audit["blocking_frontier"] == []
    assert reopened_audit["candidate_frontier"] == audit["candidate_frontier"]


def test_public_w6c_inputs_never_turn_caller_claims_into_closeout_authority() -> None:
    basis = _compile_basis()
    facets, governed_rules = _catalog_inputs(basis)

    legacy_facets = tuple(
        {
            **row,
            "facet_id": f"legacy:{row['facet_type']}",
            "metadata": {},
        }
        for row in facets
    )
    forged_intent_id = f"{basis.case.intent_id}-caller-forged"
    forged_case = basis.case.model_copy(update={"intent_id": forged_intent_id})
    forged_facets = tuple(
        {
            **row,
            "metadata": {**row["metadata"], "intent_id": forged_intent_id},
        }
        for row in facets
    )
    assert forged_case.case_id == basis.case.case_id

    variants = (
        ("missing-source-case", facets, None),
        ("legacy-renamed-without-markers", legacy_facets, None),
        ("caller-forged-case-and-matching-metadata", forged_facets, forged_case),
    )
    for run_id, supplied_facets, supplied_case in variants:
        graph = compile_obligation_graph(
            run_id=f"w6c-{run_id}",
            facets=supplied_facets,
            source_case=supplied_case,
            governed_rules=governed_rules,
            generated_at=_NOW,
            intent_text=_INTENT.text,
        )
        _assert_candidate_only(graph)
        audit = obligation_graph_audit_surface(graph)
        assert audit["effective_source_basis_status"] == "not_established"
        assert audit["blocking_frontier"] == []
        assert (
            "closeout_effect_without_verified_facet_source"
            in audit["effective_authority_boundary"]["may_not_use_for"]
        )


def test_v2_writer_and_audit_reject_caller_forged_authority_boundary(tmp_path: Path) -> None:
    from pydantic import ValidationError

    graph = _compile_basis().obligation_graph
    assert graph is not None
    _assert_candidate_only(graph)
    forged = graph.model_copy(
        update={
            "authority_boundary": {
                **graph.authority_boundary,
                "authoritative_for": (
                    "obligation_candidate_visibility",
                    "obligation_bundle_deduplication",
                    "candidate_frontier_selection",
                    "obligation_frontier_selection",
                ),
            }
        }
    )

    with pytest.raises(ValidationError):
        write_obligation_graph_artifact(forged, tmp_path)
    with pytest.raises(ValidationError):
        obligation_graph_audit_surface(forged)


def test_v1_audit_preserves_historical_bytes_but_withholds_effective_frontier(
    tmp_path: Path,
) -> None:
    graph = _compile_basis().obligation_graph
    assert graph is not None
    _assert_candidate_only(graph)
    selected = graph.candidate_frontier[0]
    historical_item = FrontierItem(
        frontier_id=f"historical-{selected.bundle_id}",
        bundle_id=selected.bundle_id,
        bundle_key=selected.bundle_key,
        priority_class=selected.canonical_priority,
        obligation_text=selected.canonical_obligation_text,
        source_classes=selected.source_classes,
        candidate_refs=selected.candidate_refs,
        marginal_assurance_value=selected.marginal_assurance_value,
        expected_cost=selected.expected_cost,
        degradation_risk=selected.degradation_risk,
        reviewer_burden_minutes=selected.reviewer_burden_minutes,
        complexity_cost=selected.complexity_cost,
        deadline_binding=selected.deadline_binding,
        metadata={"historical_record": True},
    )
    payload = graph.model_dump(mode="json")
    payload["schema_version"] = "policyos.obligation_graph.v1"
    payload["contract_id"] = "policy_design_case.obligation_graph.v1"
    payload.pop("source_basis_status", None)
    payload.pop("candidate_frontier", None)
    payload["blocking_frontier"] = [historical_item.model_dump(mode="json")]
    original_bytes = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    artifact_path = tmp_path / "historical-obligation-graph-v1.json"
    artifact_path.write_bytes(original_bytes)

    historical = ObligationGraph.model_validate_json(artifact_path.read_bytes())
    assert historical.schema_version == "policyos.obligation_graph.v1"
    audit = obligation_graph_audit_surface(historical)

    assert artifact_path.read_bytes() == original_bytes
    assert audit["historical_blocking_frontier"] == [historical_item.model_dump(mode="json")]
    assert audit["blocking_frontier"] == []
    assert audit["effective_source_basis_status"] == "not_established"
    assert audit["candidate_frontier"]
    assert {item["bundle_id"] for item in audit["candidate_frontier"]} == {
        historical_item.bundle_id
    }
