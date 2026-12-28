from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.scientist.evidence.claims.export import (
    ClaimExportAudience,
    ClaimLedgerExport,
    _blocked_claim_summary,
    _claim_ledger_summary,
    _claim_publication_ready,
    _format_resolved_claim_ledger,
    _legacy_claim_ledger_export_status,
)
from polisyos.scientist.evidence.claims.head_index import (
    ClaimBridgePendingProjection,
    ClaimBridgePendingStatement,
    PersistedClaimBridgePending,
)
from polisyos.scientist.evidence.claims.lifecycle import (
    AppendOnlyClaimLedger,
    ClaimLifecycleAction,
    ClaimLifecycleEvent,
)
from polisyos.scientist.evidence.claims.models import (
    AlternativeRecord,
    BaselineRecord,
    BaselineType,
    ClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSupportStatus,
    ClaimType,
    ClaimUse,
)
from polisyos.scientist.evidence.claims.readiness import (
    ledger_has_publication_blockers,
    ledger_publishability_counts,
    normalize_claim_readiness,
    summarize_ledger_readiness,
)
from polisyos.scientist.methods.search.readiness import DecisionReadiness


def _ref(suffix: str = "1") -> ArtifactRef:
    return ArtifactRef(
        artifact_id="sha256:" + suffix * 64,
        kind="scientist.test",
        media_type="application/json",
    )


def _claim(
    claim_id: str,
    *,
    publishability: ClaimPublishability,
) -> ClaimRecord:
    return ClaimRecord(
        claim_id=claim_id,
        run_id="run_export",
        claim_type=ClaimType.FACTUAL,
        text=f"{claim_id} text.",
        support_status=ClaimSupportStatus.SUPPORTED,
        publishability=publishability,
        readiness_level=DecisionReadiness.ANALYST_ADVISORY,
        evidence_refs=[_ref("1")],
        blocked_reasons=["blocked"] if publishability is ClaimPublishability.BLOCKED else [],
    )


@pytest.mark.parametrize("audience", list(ClaimExportAudience))
@pytest.mark.parametrize(
    ("epoch_ids", "batch_refs", "expected_pending"),
    [
        ((), (), False),
        (("epoch-batch-a",), (), True),
        (("epoch-batch-a",), (_ref("2"),), True),
        ((), (_ref("2"),), True),
    ],
)
def test_epoch_pending_is_exported_and_keeps_publication_limited(
    audience: ClaimExportAudience,
    epoch_ids: tuple[str, ...],
    batch_refs: tuple[ArtifactRef, ...],
    expected_pending: bool,
) -> None:
    ledger = AppendOnlyClaimLedger(
        run_id="run_export",
        current_claims=[_claim("claim_public", publishability=ClaimPublishability.PUBLISHABLE)],
    )
    projection = ClaimBridgePendingProjection(
        unmaterialized_batch_receipt_refs=batch_refs,
        epoch_pending_batch_ids=epoch_ids,
        unresolved_mapping=expected_pending,
        completed_batch_denominator_established=True,
    )

    report = _format_resolved_claim_ledger(ledger, audience=audience, pending_projection=projection)
    # The consumer sees the same limited/current decision after serialization.
    report = ClaimLedgerExport.model_validate_json(report.model_dump_json())

    assert report.metadata.get("epoch_pending_batch_ids", []) == list(epoch_ids)
    assert ("epoch_pending_batch_ids" in report.metadata) is bool(epoch_ids)
    assert report.metadata["pending_batch_receipt_refs"] == [
        str(ref.artifact_id) for ref in batch_refs
    ]
    assert report.metadata["pending_receipt_refs"] == []
    assert report.metadata["claim_bridge_pending"] is expected_pending
    assert report.metadata["claim_currentness"] == (
        "not_established" if expected_pending else "current"
    )
    assert report.metadata["pending_mapping_unresolved"] is expected_pending
    assert report.claims[0].visible is not (
        audience is ClaimExportAudience.PUBLIC and expected_pending
    )
    assert report.omitted_claim_ids == (
        ["claim_public"] if audience is ClaimExportAudience.PUBLIC and expected_pending else []
    )
    assert _claim_publication_ready(
        {ClaimPublishability.PUBLISHABLE.value: 1},
        claim_currentness=report.metadata["claim_currentness"],
        claim_bridge_pending=report.metadata["claim_bridge_pending"],
        require_current_head=True,
    ) is (not expected_pending)


def test_epoch_pending_composes_with_existing_bridge_pending_and_blocked_claims() -> None:
    ledger = AppendOnlyClaimLedger(
        run_id="run_export",
        current_claims=[
            _claim("claim_public", publishability=ClaimPublishability.PUBLISHABLE),
            _claim("claim_blocked", publishability=ClaimPublishability.BLOCKED),
        ],
    )
    pending_ref, receipt_ref, packet_ref, mapping_ref, other_receipt = (
        _ref("1"),
        _ref("2"),
        _ref("3"),
        _ref("4"),
        _ref("5"),
    )
    pending = PersistedClaimBridgePending(
        pending_ref=pending_ref,
        pending_content_hash=str(pending_ref.artifact_id),
        statement=ClaimBridgePendingStatement(
            batch_receipt_ref=receipt_ref,
            batch_receipt_content_hash=str(receipt_ref.artifact_id),
            decision_packet_ref=packet_ref,
            decision_packet_content_hash=str(packet_ref.artifact_id),
            requested_query_context_ref=str(_ref("6").artifact_id),
            target_mapping_ref=mapping_ref,
            target_mapping_content_hash=str(mapping_ref.artifact_id),
            ordered_affected_claim_ids=("claim_public",),
            expected_head_ref=_ref("7"),
            mapping_status="resolved",
            limitation_code=None,
        ),
    )
    projection = ClaimBridgePendingProjection(
        active_pendings=(pending,),
        unmaterialized_batch_receipt_refs=(other_receipt,),
        epoch_pending_batch_ids=("epoch-batch-a",),
        ordered_affected_claim_ids=("claim_public",),
        unresolved_mapping=True,
        completed_batch_denominator_established=True,
    )

    report = _format_resolved_claim_ledger(
        ledger, audience=ClaimExportAudience.PUBLIC, pending_projection=projection
    )

    assert report.metadata["pending_receipt_refs"] == [str(pending_ref.artifact_id)]
    assert report.metadata["pending_batch_receipt_refs"] == [
        str(receipt_ref.artifact_id),
        str(other_receipt.artifact_id),
    ]
    assert report.metadata["epoch_pending_batch_ids"] == ["epoch-batch-a"]
    assert report.metadata["claim_bridge_pending"] is True
    assert report.metadata["claim_currentness"] == "not_established"
    assert report.blocked_claim_ids == ["claim_blocked"]
    assert report.omitted_claim_ids == ["claim_public", "claim_blocked"]
    assert all(not claim.visible for claim in report.claims)


def test_reviewer_and_machine_exports_keep_blocked_and_superseded_claims_visible() -> None:
    ledger = AppendOnlyClaimLedger(
        run_id="run_export",
        current_claims=[
            _claim("claim_public", publishability=ClaimPublishability.PUBLISHABLE),
            _claim("claim_blocked", publishability=ClaimPublishability.BLOCKED),
        ],
        events=[
            ClaimLifecycleEvent(
                event_id="event_superseded",
                claim_id="claim_blocked",
                run_id="run_export",
                action=ClaimLifecycleAction.SUPERSEDED,
                occurred_at=datetime(2026, 4, 28, tzinfo=UTC),
                actor_id="reviewer",
                reason="Replaced with narrower claim.",
                metadata={"superseded_by_claim_id": "claim_public"},
            )
        ],
    )

    pending = ClaimBridgePendingProjection(
        completed_batch_denominator_established=True,
    )
    reviewer = _format_resolved_claim_ledger(
        ledger, audience=ClaimExportAudience.REVIEWER, pending_projection=pending
    )
    machine = _format_resolved_claim_ledger(
        ledger, audience=ClaimExportAudience.MACHINE, pending_projection=pending
    )
    public = _format_resolved_claim_ledger(
        ledger, audience=ClaimExportAudience.PUBLIC, pending_projection=pending
    )

    assert all(claim.visible for claim in reviewer.claims)
    assert all(claim.visible for claim in machine.claims)
    assert "claim_blocked" in public.omitted_claim_ids
    assert reviewer.blocked_claim_ids == ["claim_blocked"]
    assert reviewer.superseded_claim_ids == ["claim_blocked"]
    assert public.metadata["lifecycle_events"] == []
    assert public.metadata["lifecycle_event_export"] == {
        "status": "not_exported_by_audience_policy",
        "event_count": None,
        "complete": False,
    }
    assert public.metadata["retention_window"] == {
        "status": "not_exported_by_audience_policy",
    }


def test_unresolved_counterevidence_is_visible_without_weakening_a_block() -> None:
    counterevidence_ref = _ref("2")
    blocked = _claim("claim_blocked", publishability=ClaimPublishability.BLOCKED).model_copy(
        update={
            "support_status": ClaimSupportStatus.CONTESTED,
            "counterevidence_refs": [counterevidence_ref],
        }
    )
    ledger = AppendOnlyClaimLedger(run_id="run_export", current_claims=[blocked])
    pending = ClaimBridgePendingProjection(completed_batch_denominator_established=True)

    reviewer = _format_resolved_claim_ledger(
        ledger,
        audience=ClaimExportAudience.REVIEWER,
        pending_projection=pending,
        unresolved_sources=frozenset({"claim_blocked"}),
    )
    public = _format_resolved_claim_ledger(
        ledger,
        audience=ClaimExportAudience.PUBLIC,
        pending_projection=pending,
        unresolved_sources=frozenset({"claim_blocked"}),
    )

    (reviewer_claim,) = reviewer.claims
    assert reviewer_claim.visible is True
    assert reviewer_claim.publishability == ClaimPublishability.BLOCKED.value
    assert reviewer_claim.support_status == ClaimSupportStatus.NOT_EVALUABLE.value
    assert reviewer_claim.counterevidence_refs == [counterevidence_ref]
    assert "claim_evidence_not_resolved" in reviewer_claim.blocked_reasons
    (public_claim,) = public.claims
    assert not public_claim.visible
    assert public_claim.counterevidence_refs == []


@pytest.mark.parametrize("audience", list(ClaimExportAudience))
def test_source_rights_withholding_redacts_claim_for_every_audience(
    audience: ClaimExportAudience,
) -> None:
    ledger = AppendOnlyClaimLedger(
        run_id="run_export",
        current_claims=[
            _claim("claim_public", publishability=ClaimPublishability.PUBLISHABLE),
        ],
    )

    report = _format_resolved_claim_ledger(
        ledger,
        audience=audience,
        pending_projection=ClaimBridgePendingProjection(
            completed_batch_denominator_established=True,
        ),
        withheld_source_claims=frozenset({"claim_public"}),
    )

    (claim,) = report.claims
    assert claim.visible is False
    assert claim.omission_reason == "claim_source_rights_unavailable"
    assert claim.text == ""


def test_machine_export_includes_bounded_retention_window() -> None:
    ledger = AppendOnlyClaimLedger(
        run_id="run_export",
        current_claims=[
            _claim("claim_public", publishability=ClaimPublishability.PUBLISHABLE),
        ],
        events=[
            ClaimLifecycleEvent(
                event_id="event_created",
                claim_id="claim_public",
                run_id="run_export",
                action=ClaimLifecycleAction.CREATED,
                occurred_at=datetime(2026, 4, 28, tzinfo=UTC),
                actor_id="node",
                reason="Initial projection.",
            ),
            ClaimLifecycleEvent(
                event_id="event_reviewed",
                claim_id="claim_public",
                run_id="run_export",
                action=ClaimLifecycleAction.REVIEWED,
                occurred_at=datetime(2026, 4, 29, tzinfo=UTC),
                actor_id="reviewer",
                reason="Reviewed for publication.",
            ),
        ],
        retention_policy={"max_events": 1},
    )

    machine = _format_resolved_claim_ledger(
        ledger,
        audience=ClaimExportAudience.MACHINE,
        pending_projection=ClaimBridgePendingProjection(
            completed_batch_denominator_established=True,
        ),
    )

    assert machine.metadata["retention_window"] == {
        "retention_applied": True,
        "max_events": 1,
        "included_event_count": 1,
        "included_event_ids": ["event_reviewed"],
        "omitted_event_count": 1,
        "omitted_event_ids_sample": ["event_created"],
        "omitted_event_ids_sample_complete": True,
    }
    assert machine.metadata["lifecycle_event_export"] == {
        "status": "complete",
        "event_count": 2,
        "complete": True,
    }
    assert [event["event_id"] for event in machine.metadata["lifecycle_events"]] == [
        "event_created",
        "event_reviewed",
    ]


@pytest.mark.parametrize("withdrawal_index", [0, 500])
def test_machine_export_keeps_complete_history_and_bounds_retention_metadata(
    withdrawal_index: int,
) -> None:
    ledger = AppendOnlyClaimLedger(
        run_id="run_export",
        current_claims=[
            _claim("claim_public", publishability=ClaimPublishability.PUBLISHABLE),
        ],
        events=[
            ClaimLifecycleEvent(
                event_id=("event-late-exception" if index == 500 else f"event-{index:04d}"),
                claim_id="claim_public",
                run_id="run_export",
                action=(
                    ClaimLifecycleAction.WITHDRAWN
                    if index == withdrawal_index
                    else ClaimLifecycleAction.REVIEWED
                ),
                occurred_at=datetime(2026, 4, 28, tzinfo=UTC) + timedelta(seconds=index),
                actor_id="reviewer",
                reason="Late exception must remain available in complete history.",
            )
            for index in range(501)
        ],
        retention_policy={"max_events": 500},
    )

    machine = _format_resolved_claim_ledger(
        ledger,
        audience=ClaimExportAudience.MACHINE,
        pending_projection=ClaimBridgePendingProjection(
            completed_batch_denominator_established=True,
        ),
    )

    window = machine.metadata["retention_window"]
    assert window["retention_applied"] is True
    assert window["max_events"] == 500
    assert window["included_event_count"] == 500
    assert window["omitted_event_count"] == 1
    assert window["omitted_event_ids_sample"] == ["event-0000"]
    assert window["omitted_event_ids_sample_complete"] is True
    assert window["included_event_ids"][0] == "event-0001"
    assert window["included_event_ids"][-1] == "event-late-exception"
    assert machine.metadata["lifecycle_event_export"] == {
        "status": "complete",
        "event_count": 501,
        "complete": True,
    }
    exported_events = machine.metadata["lifecycle_events"]
    assert len(exported_events) == 501
    assert exported_events[withdrawal_index]["action"] == ClaimLifecycleAction.WITHDRAWN.value
    assert exported_events[-1]["event_id"] == "event-late-exception"
    assert [event["event_id"] for event in exported_events] == [
        *(f"event-{index:04d}" for index in range(500)),
        "event-late-exception",
    ]


def test_packet_summary_requires_publishable_claims_without_missing_sources() -> None:
    internal = _claim(
        "claim_internal",
        publishability=ClaimPublishability.INTERNAL_ONLY,
    )
    publishable = _claim(
        "claim_publishable",
        publishability=ClaimPublishability.PUBLISHABLE,
    )
    unresolved_source = normalize_claim_readiness(
        ClaimRecord(
            claim_id="claim_unresolved_source",
            run_id="run_export",
            claim_type=ClaimType.CAUSAL,
            text="The policy increased use.",
            support_status=ClaimSupportStatus.NOT_EVALUABLE,
            publishability=ClaimPublishability.DRAFT,
            readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
        )
    )

    internal_only = _claim_ledger_summary(ClaimLedger(run_id="run_export", claims=[internal]))
    mixed = _claim_ledger_summary(ClaimLedger(run_id="run_export", claims=[internal, publishable]))
    source_unresolved = _claim_ledger_summary(
        ClaimLedger(run_id="run_export", claims=[publishable, unresolved_source])
    )

    assert internal_only["publication_ready"] is False
    assert mixed["publication_ready"] is True
    assert mixed["publishability_counts"]["internal_only"] == 1
    assert mixed["publishability_counts"]["publishable"] == 1
    assert source_unresolved["publication_ready"] is False
    assert source_unresolved["review_required_claim_ids"] == ["claim_unresolved_source"]


def test_missing_comparison_narrows_only_the_superiority_claim_in_both_ledger_versions() -> None:
    plain = _claim("budget", publishability=ClaimPublishability.PUBLISHABLE)
    distinct = ClaimRecord(
        claim_id="cheapest",
        run_id=plain.run_id,
        claim_type=ClaimType.WELFARE,
        claim_use=ClaimUse.SUPERIORITY,
        text="This is the cheapest option.",
        support_status=ClaimSupportStatus.SUPPORTED,
        publishability=ClaimPublishability.PUBLISHABLE,
        readiness_level=DecisionReadiness.ANALYST_ADVISORY,
        evidence_refs=[_ref("2")],
        baseline_refs=["unchanged"],
        alternative_refs=["grant"],
    )
    snapshot = ClaimLedger(
        run_id=plain.run_id,
        claims=[plain, distinct],
        baseline_records=[
            BaselineRecord(
                run_id=plain.run_id,
                baseline_id="unchanged",
                baseline_type=BaselineType.STATUS_QUO,
                label="Status quo",
                description="Keep the current policy",
            )
        ],
        alternative_records=[
            AlternativeRecord(
                run_id=plain.run_id,
                alternative_id="grant",
                label="Grant",
                description="Pay a grant",
            )
        ],
    )
    assert ledger_has_publication_blockers(snapshot)
    assert ledger_publishability_counts(snapshot)["review_required"] == 1
    assert summarize_ledger_readiness(snapshot)["publication_ready"] is False
    history = AppendOnlyClaimLedger(run_id=plain.run_id, current_claims=snapshot.claims)
    pending = ClaimBridgePendingProjection(completed_batch_denominator_established=True)
    for ledger in (snapshot, history):
        before = ledger.model_dump_json()
        summary = _claim_ledger_summary(ledger)
        assert summary["publication_ready"] is False
        assert summary["review_required_claim_ids"] == [distinct.claim_id]
        assert summary["publishability_counts"]["publishable"] == 1
        public = _format_resolved_claim_ledger(
            ledger, audience=ClaimExportAudience.PUBLIC, pending_projection=pending
        )
        assert public.omitted_claim_ids == [distinct.claim_id]
        assert public.claims[0].visible and public.claims[0].text == plain.text
        assert public.claims[1].text == ""
        assert public.claims[1].blocked_reasons == []
        audit = _format_resolved_claim_ledger(
            ledger, audience=ClaimExportAudience.MACHINE, pending_projection=pending
        )
        assert audit.claims[1].publishability == ClaimPublishability.REVIEW_REQUIRED.value
        assert audit.claims[1].text == distinct.text
        assert "superiority_comparison_missing:cheapest" in audit.claims[1].blocked_reasons
        assert ledger.model_dump_json() == before


def test_packet_summaries_include_blocked_claims_and_lifecycle_status() -> None:
    ledger = ClaimLedger(
        run_id="run_export",
        claims=[
            _claim("claim_public", publishability=ClaimPublishability.PUBLISHABLE),
            _claim("claim_blocked", publishability=ClaimPublishability.BLOCKED),
        ],
    )

    summary = _claim_ledger_summary(ledger)
    blocked = _blocked_claim_summary(ledger)

    assert summary["lifecycle_status"] == "legacy_no_events"
    assert summary["blocked_claim_ids"] == ["claim_blocked"]
    assert blocked["blocked_count"] == 1
    assert blocked["blocked_claims"][0]["claim_id"] == "claim_blocked"
    assert _legacy_claim_ledger_export_status(ledger) == "legacy_no_events"
