from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from polisyos.obligation_graph import (
    FacetSnapshot,
    FrontierItem,
    ObligationCandidateInput,
    ObligationGraph,
    PriorityClass,
    SourceClass,
    compile_obligation_graph,
)
from polisyos.runtime.quality.workspace.foundry_consumption import (
    _obligation_graph_source_unestablished,
    _unverified_obligation_candidate_entries,
)


def _source_candidate_graph() -> ObligationGraph:
    return compile_obligation_graph(
        run_id="run-historical-obligation",
        facets=(
            FacetSnapshot(
                facet_id="facet:local-support",
                facet_type="instrument_type",
                value="local_support",
                concept_ref="concept://local-support",
                scope="region:example",
                authority_profile="municipal_policy",
                temporal_window="2026-Q2",
            ),
        ),
        candidate_sources=(
            ObligationCandidateInput(
                candidate_id="producer:budget-support",
                family="budget",
                obligation_text="Check available funding for the intervention.",
                source_class=SourceClass.PRODUCER_BLOCKER,
                source_ref="producer://budget-support",
                owner="team-runtime-quality",
                scope="region:example",
                authority_profile="municipal_policy",
                temporal_window="2026-Q2",
                remedy_path="verify_funding",
                priority_hint=PriorityClass.MANDATORY,
                authority_allowance_passed=True,
                admissibility_passed=True,
                current_run_relevance_passed=True,
                material_public_risk_passed=True,
                marginal_assurance_value=2.0,
                expected_cost=1.0,
                reviewer_burden_minutes=2.0,
            ),
        ),
        generated_at=datetime(2026, 6, 1, tzinfo=UTC),
    )


def _historical_v1_payload_with_frontier() -> dict[str, Any]:
    current = _source_candidate_graph()
    payload = current.model_dump(mode="json")
    bundle = current.bundle_ledger[0]
    frontier = FrontierItem(
        frontier_id=f"historical:{bundle.bundle_id}",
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
        metadata={"historical_selection": True},
    )
    payload["schema_version"] = "policyos.obligation_graph.v1"
    payload["contract_id"] = "policy_design_case.obligation_graph.v1"
    payload.pop("source_basis_status", None)
    payload.pop("candidate_frontier", None)
    payload["blocking_frontier"] = [frontier.model_dump(mode="json")]
    payload["deferred_or_rejected"] = []
    payload["authority_boundary"] = {
        "authoritative_for": ["obligation_frontier_selection"],
        "may_not_use_for": [],
    }
    return payload


def test_historical_v1_frontier_remains_a_candidate_warning() -> None:
    payload = _historical_v1_payload_with_frontier()
    assert payload["blocking_frontier"]
    assert _obligation_graph_source_unestablished(payload) is True

    entries = _unverified_obligation_candidate_entries(
        payload,
        source_ref="artifact://historical-obligation-graph",
    )

    assert len(entries) == len(payload["bundle_ledger"]) == 1
    assert entries[0].status == "warn"
    assert entries[0].cell_ref == "phase2.obligation_candidate"
    assert "source basis is not established" in entries[0].reason
    assert entries[0].constraint_id.startswith("phase2.obligation_candidate.")
    assert not entries[0].constraint_id.startswith("phase2.obligation.")


def test_v2_candidate_graph_source_is_unestablished() -> None:
    graph = _source_candidate_graph()
    assert graph.schema_version == "policyos.obligation_graph.v2"
    assert graph.source_basis_status == "not_established"
    assert graph.blocking_frontier == ()
    assert _obligation_graph_source_unestablished(graph) is True


def test_source_status_relabel_does_not_admit_v2_graph() -> None:
    graph = _source_candidate_graph()
    relabeled = graph.model_copy(update={"source_basis_status": "recomputed"})
    assert _obligation_graph_source_unestablished(relabeled) is True
    entries = _unverified_obligation_candidate_entries(
        relabeled,
        source_ref="artifact://relabelled-obligation-graph",
    )
    assert entries
    assert all(entry.status == "warn" for entry in entries)

    payload = graph.model_dump(mode="json")
    payload["source_basis_status"] = "recomputed"
    with pytest.raises(ValidationError, match="source_basis_status"):
        _unverified_obligation_candidate_entries(
            payload,
            source_ref="artifact://relabelled-obligation-graph",
        )
