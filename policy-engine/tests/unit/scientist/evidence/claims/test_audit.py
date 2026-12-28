from __future__ import annotations

from datetime import UTC, datetime

import pytest

from polisyos.core.artifacts import ArtifactWriteOptions, ProducerInfo
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.scientist.evidence.claims import persist_initial_candidate_claim_ledger
from polisyos.scientist.evidence.claims.audit import (
    CLAIM_LEDGER_V2_KIND,
    _append_only_audit_summary,
    _claim_ledger_v2_inputs,
    _load_append_only_claim_ledger,
    _load_claim_ledger_as_append_only,
    _persist_append_only_claim_ledger,
    _retention_window_for_export,
)
from polisyos.scientist.evidence.claims.ledger import _persist_claim_ledger
from polisyos.scientist.evidence.claims.lifecycle import (
    ClaimLifecycleAction,
    ClaimLifecycleEvent,
    append_lifecycle_event,
    build_initial_append_only_ledger,
)
from polisyos.scientist.evidence.claims.models import (
    ClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSupportStatus,
    ClaimType,
)
from polisyos.scientist.methods.search.readiness import DecisionReadiness


def _ref(suffix: str = "1") -> ArtifactRef:
    return ArtifactRef(
        artifact_id="sha256:" + suffix * 64,
        kind="scientist.test",
        media_type="application/json",
    )


def _ledger() -> ClaimLedger:
    return ClaimLedger(
        run_id="run_audit",
        claims=[
            ClaimRecord(
                claim_id="claim_1",
                run_id="run_audit",
                claim_type=ClaimType.FACTUAL,
                text="Claim text.",
                support_status=ClaimSupportStatus.SUPPORTED,
                publishability=ClaimPublishability.INTERNAL_ONLY,
                readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
                evidence_refs=[_ref("1")],
            )
        ],
    )


def test_initial_candidate_writer_cannot_issue_a_releasing_ledger(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    producer = ProducerInfo(component="candidate-test", version="1")
    ledger = _ledger().model_copy(update={"source_artifact_refs": [_ref("1")]})
    ref = persist_initial_candidate_claim_ledger(
        store, ledger, producer=producer, reason="Observe a candidate."
    )
    assert ref.kind == CLAIM_LEDGER_V2_KIND
    assert ref.manifest_profile_sha256
    loaded = _load_append_only_claim_ledger(store, ref)
    assert loaded.current_claims == ledger.claims
    assert [(edge.role, edge.artifact_id) for edge in store.get_manifest(ref).inputs] == [
        ("claim_lifecycle_source[0]", _ref("1").artifact_id)
    ]
    releasing = ledger.claims[0].model_copy(
        update={"claim_id": "public", "publishability": ClaimPublishability.PUBLISHABLE}
    )
    mixed = ledger.model_copy(update={"claims": [*ledger.claims, releasing]})
    with pytest.raises(ValueError, match="candidate_claim_ledger_requires_non_releasing_claims"):
        persist_initial_candidate_claim_ledger(store, mixed, producer=producer, reason="Invalid.")


def test_append_only_claim_ledger_persists_and_loads(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    legacy_ref = _persist_claim_ledger(store, _ledger())
    append_only = build_initial_append_only_ledger(
        _ledger(),
        actor_id="node",
        reason="Initial projection.",
        occurred_at=datetime(2026, 4, 28, tzinfo=UTC),
        base_ledger_ref=legacy_ref,
    )

    ref = _persist_append_only_claim_ledger(
        store,
        append_only,
        inputs=_claim_ledger_v2_inputs(base_ledger_ref=legacy_ref),
    )
    loaded = _load_append_only_claim_ledger(store, ref)
    manifest = store.get_manifest(ref.artifact_id)

    assert ref.kind == CLAIM_LEDGER_V2_KIND
    assert loaded == append_only
    assert {item.role for item in manifest.inputs} == {"base_claim_ledger"}


def test_append_only_loader_rejects_removed_selected_manifest_view(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    legacy_ref = _persist_claim_ledger(store, _ledger())
    append_only = build_initial_append_only_ledger(
        _ledger(),
        actor_id="node",
        reason="Initial profile-selection fixture.",
        occurred_at=datetime(2026, 4, 28, tzinfo=UTC),
        base_ledger_ref=legacy_ref,
    )
    default_ref = _persist_append_only_claim_ledger(
        store,
        append_only,
        inputs=_claim_ledger_v2_inputs(base_ledger_ref=legacy_ref),
    )
    raw = store.get_bytes(default_ref)
    default_manifest = store.get_manifest(default_ref)
    selected_ref = store.put_bytes(
        raw,
        ArtifactWriteOptions(
            kind=default_ref.kind,
            media_type=default_ref.media_type,
            schema=default_manifest.artifact_schema,
            canon=default_manifest.canon,
            inputs=[],
        ),
    )
    assert selected_ref.artifact_id == default_ref.artifact_id
    assert selected_ref.manifest_profile_sha256 != default_ref.manifest_profile_sha256
    assert _load_append_only_claim_ledger(store, selected_ref) == append_only

    absent_profile = next(
        f"sha256:{digit * 64}"
        for digit in "0123456789abcdef"
        if f"sha256:{digit * 64}"
        not in {
            default_ref.manifest_profile_sha256,
            selected_ref.manifest_profile_sha256,
        }
        and not store.has_manifest_view(selected_ref.artifact_id, f"sha256:{digit * 64}")
    )
    assert not store.has_manifest_view(selected_ref.artifact_id, absent_profile)
    missing_view = selected_ref.model_copy(update={"manifest_profile_sha256": absent_profile})
    with pytest.raises((KeyError, OSError, ValueError)):
        _load_append_only_claim_ledger(store, missing_view)


def test_legacy_claim_ledger_loads_as_append_only_compatibility_view(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    legacy_ref = _persist_claim_ledger(store, _ledger())

    loaded = _load_claim_ledger_as_append_only(store, legacy_ref)

    assert loaded.schema_version == "2.0"
    assert loaded.base_ledger_ref == legacy_ref
    assert loaded.retention_policy["legacy_status"] == "legacy_no_events"


def test_append_then_persist_claim_event_preserves_actor_and_order(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    append_only = build_initial_append_only_ledger(
        _ledger(),
        actor_id="node",
        reason="Initial projection.",
        occurred_at=datetime(2026, 4, 28, tzinfo=UTC),
    )
    event = ClaimLifecycleEvent(
        event_id="event_reviewed",
        claim_id="claim_1",
        run_id="run_audit",
        action=ClaimLifecycleAction.REVIEWED,
        occurred_at=datetime(2026, 4, 29, tzinfo=UTC),
        actor_id="reviewer_1",
        reason="Reviewed by policy owner.",
        reviewer_refs=[_ref("2")],
    )

    updated = append_lifecycle_event(append_only, event)
    ref = _persist_append_only_claim_ledger(store, updated)
    loaded = _load_append_only_claim_ledger(store, ref)
    summary = _append_only_audit_summary(loaded)

    assert updated.events[-1] == event
    assert summary["event_count"] == 2
    assert summary["actor_ids"] == ["node", "reviewer_1"]
    assert summary["append_only_ordered"] is True


def test_retention_window_is_bounded_without_mutating_ledger() -> None:
    append_only = build_initial_append_only_ledger(
        _ledger(),
        actor_id="node",
        reason="Initial projection.",
        occurred_at=datetime(2026, 4, 28, tzinfo=UTC),
        retention_policy={"max_events": 1},
    )
    event = ClaimLifecycleEvent(
        event_id="event_reviewed",
        claim_id="claim_1",
        run_id="run_audit",
        action=ClaimLifecycleAction.REVIEWED,
        occurred_at=datetime(2026, 4, 29, tzinfo=UTC),
        actor_id="reviewer_1",
        reason="Reviewed by policy owner.",
    )
    append_only = append_only.model_copy(update={"events": [*append_only.events, event]})

    window = _retention_window_for_export(append_only)

    assert window["retention_applied"] is True
    assert window["max_events"] == 1
    assert window["included_event_count"] == 1
    assert window["included_event_ids"] == ["event_reviewed"]
    assert window["omitted_event_count"] == 1
    assert window["omitted_event_ids_sample"] == [append_only.events[0].event_id]
    assert window["omitted_event_ids_sample_complete"] is True
