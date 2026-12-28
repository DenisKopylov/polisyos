"""Compatibility and candidate-only invariants for obligation graph schema v2."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from polisyos.obligation_graph import (
    BundleKey,
    CandidateLedgerEntry,
    ComplexityBudget,
    DeadlineBinding,
    DeferredObligationRecord,
    DeferredState,
    FrontierItem,
    ObligationBundle,
    ObligationGraph,
    PriorityClass,
    SourceClass,
)

NOW = datetime(2026, 12, 15, tzinfo=UTC)


def _bundle(
    bundle_id: str = "bundle:selected",
    priority: PriorityClass = PriorityClass.CANDIDATE,
) -> ObligationBundle:
    key = BundleKey(
        family="data",
        scope="local",
        authority_profile="candidate",
        temporal_window="case_lifecycle",
        remedy_path="source_evidence",
    )
    return ObligationBundle(
        bundle_id=bundle_id,
        bundle_key=key,
        canonical_obligation_text="Establish the facet source before promotion.",
        canonical_priority=priority,
        child_count=1,
        candidate_refs=(f"candidate:{bundle_id}",),
        ledger_entry_refs=(f"entry:{bundle_id}",),
        source_classes=(SourceClass.GOVERNED_RULE,),
        dominance_reason="single_candidate",
        marginal_assurance_value=1.0,
        expected_cost=0.0,
        degradation_risk=0.0,
        reviewer_burden_minutes=0.0,
        complexity_cost=1.0,
        deadline_binding=DeadlineBinding(owner="team-policy", escalation_owner="team-policy-lead"),
    )


def _candidate_entry(bundle: ObligationBundle) -> CandidateLedgerEntry:
    return CandidateLedgerEntry(
        ledger_entry_id=bundle.ledger_entry_refs[0],
        candidate_id=bundle.candidate_refs[0],
        family=bundle.family,
        obligation_text=bundle.canonical_obligation_text,
        source_class=SourceClass.GOVERNED_RULE,
        source_ref="rule://source-check",
        owner="team-policy",
        scope=bundle.scope,
        authority_profile=bundle.authority_profile,
        temporal_window=bundle.temporal_window,
        remedy_path=bundle.remedy_path,
        bundle_key=bundle.bundle_key,
        source_ceiling=PriorityClass.CANDIDATE,
        effective_priority=PriorityClass.CANDIDATE,
        ceiling_reason="facet_source_not_established",
        authority_allowance_passed=False,
        admissibility_passed=False,
        current_run_relevance_passed=True,
        material_public_risk_passed=False,
        marginal_assurance_value=1.0,
        expected_cost=0.0,
        degradation_risk=0.0,
        reviewer_burden_minutes=0.0,
        complexity_cost=1.0,
        observed_at=NOW,
    )


def _deferred(
    bundle: ObligationBundle,
    reason: str = "facet_source_not_established",
) -> DeferredObligationRecord:
    return DeferredObligationRecord(
        bundle_id=bundle.bundle_id,
        bundle_key=bundle.bundle_key,
        state=DeferredState.DEFERRED,
        reason=reason,
        owner="team-policy",
        observed_at=NOW,
        reopen_trigger="Resolve and verify the facet source artifact.",
        candidate_refs=bundle.candidate_refs,
        priority_class=bundle.canonical_priority,
    )


def _candidate_graph(**updates: object) -> ObligationGraph:
    selected = _bundle()
    budget_deferred = _bundle("bundle:budget-deferred", PriorityClass.MANDATORY)
    values: dict[str, object] = {
        "schema_version": "policyos.obligation_graph.v2",
        "contract_id": "policy_design_case.obligation_graph.v2",
        "graph_id": "graph:unverified-source",
        "run_id": "run:unverified-source",
        "generated_at": NOW,
        "candidate_ledger": (_candidate_entry(selected), _candidate_entry(budget_deferred)),
        "bundle_ledger": (selected, budget_deferred),
        "blocking_frontier": (),
        "source_basis_status": "not_established",
        "candidate_frontier": (selected,),
        "authority_boundary": {
            "authoritative_for": (
                "obligation_candidate_visibility",
                "obligation_bundle_deduplication",
                "candidate_frontier_selection",
            ),
            "may_not_use_for": (
                "obligation_frontier_selection",
                "closeout_effect_without_verified_facet_source",
                "publication_authority",
            ),
        },
        "deferred_or_rejected": (
            _deferred(selected),
            _deferred(budget_deferred, "complexity_budget_exceeded"),
        ),
        "complexity_budget": ComplexityBudget(),
        "runtime_event_ref": "event:unverified-source",
        "evidence_ref": "evidence:unverified-source",
    }
    values.update(updates)
    return ObligationGraph.model_validate(values)


def _frontier_item(bundle: ObligationBundle) -> FrontierItem:
    return FrontierItem(
        frontier_id="frontier:source",
        bundle_id=bundle.bundle_id,
        bundle_key=bundle.bundle_key,
        priority_class=bundle.canonical_priority,
        obligation_text=bundle.canonical_obligation_text,
        source_classes=bundle.source_classes,
        candidate_refs=bundle.candidate_refs,
        marginal_assurance_value=bundle.marginal_assurance_value,
        expected_cost=bundle.expected_cost,
        degradation_risk=bundle.degradation_risk,
        reviewer_burden_minutes=bundle.reviewer_burden_minutes,
        complexity_cost=bundle.complexity_cost,
        deadline_binding=bundle.deadline_binding,
    )


def test_synthetic_v1_payload_replays_without_new_serialized_fields() -> None:
    legacy = ObligationGraph(
        graph_id="graph:legacy-v1",
        run_id="run:legacy-v1",
        generated_at=NOW,
        complexity_budget=ComplexityBudget(),
        runtime_event_ref="event:legacy-v1",
        evidence_ref="evidence:legacy-v1",
    )
    legacy_bytes = legacy.model_dump_json()
    payload = json.loads(legacy_bytes)

    assert legacy.schema_version == "policyos.obligation_graph.v1"
    assert legacy.contract_id == "policy_design_case.obligation_graph.v1"
    assert "source_basis_status" not in payload
    assert "candidate_frontier" not in payload
    assert ObligationGraph.model_validate_json(legacy_bytes).model_dump_json() == legacy_bytes


def test_v1_rejects_candidate_only_fields() -> None:
    with pytest.raises(ValidationError, match="candidate_source_fields_require_schema_v2"):
        ObligationGraph(
            graph_id="graph:legacy-v1",
            run_id="run:legacy-v1",
            generated_at=NOW,
            candidate_frontier=(_bundle(),),
            complexity_budget=ComplexityBudget(),
            runtime_event_ref="event:legacy-v1",
            evidence_ref="evidence:legacy-v1",
        )


def test_schema_v1_rejects_v2_contract_identifier() -> None:
    with pytest.raises(ValidationError, match="schema_v1_requires_contract_v1"):
        ObligationGraph(
            contract_id="policy_design_case.obligation_graph.v2",
            graph_id="graph:legacy-v1",
            run_id="run:legacy-v1",
            generated_at=NOW,
            complexity_budget=ComplexityBudget(),
            runtime_event_ref="event:legacy-v1",
            evidence_ref="evidence:legacy-v1",
        )


def test_schema_v2_rejects_v1_contract_identifier() -> None:
    data = _candidate_graph().model_dump(mode="python")
    data["contract_id"] = "policy_design_case.obligation_graph.v1"

    with pytest.raises(ValidationError, match="schema_v2_requires_contract_v2"):
        ObligationGraph.model_validate(data)


def test_v2_keeps_budget_selection_and_source_limitation_visible() -> None:
    graph = _candidate_graph()
    payload = graph.model_dump(mode="json")

    assert graph.blocking_frontier == ()
    assert graph.candidate_frontier == (graph.bundle_ledger[0],)
    assert payload["source_basis_status"] == "not_established"
    assert len(payload["candidate_frontier"]) == 1
    assert graph.deferred_or_rejected[0].reason == "facet_source_not_established"
    assert graph.deferred_or_rejected[1].reason == "complexity_budget_exceeded"
    assert graph.selection_partition_complete
    assert graph.unselected_mandatory == graph.candidate_unselected_mandatory
    assert graph.unselected_mandatory == (graph.deferred_or_rejected[1],)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("missing_status", "candidate_source_basis_status_not_established"),
        ("tampered_candidate", "candidate_frontier_must_match_bundle_ledger"),
        ("added_candidate", "candidate_frontier_must_match_bundle_ledger"),
        ("duplicate_candidate", "candidate_source_frontier_ids_not_unique"),
        ("wrong_deferred_reason", "candidate_source_deferred_partition_incomplete"),
        ("missing_deferred", "candidate_source_deferred_partition_incomplete"),
        ("duplicate_source_deferred", "candidate_source_deferred_bundle_ids_not_unique"),
        ("spoof_authority", "candidate_source_authority_boundary_exceeded"),
        ("missing_authority_fence", "candidate_source_authority_boundary_incomplete"),
    ],
)
def test_v2_rejects_candidate_substitution_and_incomplete_source_deferral(
    mutation: str,
    message: str,
) -> None:
    data = _candidate_graph().model_dump(mode="python")
    if mutation == "missing_status":
        data["source_basis_status"] = None
    elif mutation == "tampered_candidate":
        changed = _bundle().model_copy(
            update={"canonical_obligation_text": "Changed after bundle compilation."}
        )
        data["candidate_frontier"] = (changed,)
    elif mutation == "added_candidate":
        data["candidate_frontier"] = (*data["candidate_frontier"], _bundle("bundle:added"))
    elif mutation == "duplicate_candidate":
        data["candidate_frontier"] = (*data["candidate_frontier"], data["candidate_frontier"][0])
    elif mutation == "wrong_deferred_reason":
        changed_record = dict(data["deferred_or_rejected"][0])
        changed_record["reason"] = "source_checked"
        data["deferred_or_rejected"] = (
            changed_record,
            data["deferred_or_rejected"][1],
        )
    elif mutation == "spoof_authority":
        data["authority_boundary"] = {
            "authoritative_for": ("obligation_frontier_selection",),
            "may_not_use_for": (
                "obligation_frontier_selection",
                "closeout_effect_without_verified_facet_source",
            ),
        }
    elif mutation == "missing_authority_fence":
        data["authority_boundary"] = {
            "authoritative_for": ("candidate_frontier_selection",),
            "may_not_use_for": ("obligation_frontier_selection",),
        }
    elif mutation == "duplicate_source_deferred":
        data["deferred_or_rejected"] = (
            *data["deferred_or_rejected"],
            data["deferred_or_rejected"][0],
        )
    else:
        data["deferred_or_rejected"] = (data["deferred_or_rejected"][1],)

    with pytest.raises(ValidationError, match=message):
        ObligationGraph.model_validate(data)


def test_v2_rejects_a_false_blocking_frontier() -> None:
    bundle = _bundle()

    with pytest.raises(ValidationError, match="unestablished_candidate_source_cannot_block"):
        _candidate_graph(blocking_frontier=(_frontier_item(bundle),))


def test_historical_mandatory_rows_remain_visible_as_candidates() -> None:
    bundle = _bundle(priority=PriorityClass.MANDATORY)
    record = _deferred(bundle, "complexity_budget_exceeded")
    legacy = ObligationGraph(
        graph_id="graph:legacy-mandatory",
        run_id="run:legacy-mandatory",
        generated_at=NOW,
        bundle_ledger=(bundle,),
        deferred_or_rejected=(record,),
        complexity_budget=ComplexityBudget(),
        runtime_event_ref="event:legacy-mandatory",
        evidence_ref="evidence:legacy-mandatory",
    )

    assert legacy.unselected_mandatory == (record,)
    assert legacy.candidate_unselected_mandatory == (record,)
