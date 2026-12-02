"""Prove completed HTE validity intents use the bounded control outbox."""

from __future__ import annotations

import pytest

from polisyos.runtime.http.services.control_plane_store import (
    _COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
    ControlPlaneStore,
)


def test_completed_hte_validity_page_is_topic_scoped_and_freezes_arrivals(tmp_path) -> None:
    """Unrelated rows cannot starve a frozen HTE source-update page."""
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite3")
    for index in range(130):
        store.enqueue_outbox_event(
            topic="control.search.hte_completed",
            event_key=f"search-before:{index}",
            job_id=f"search-before-{index}",
            run_id=f"search-before-run-{index}",
            payload={"completed_event_id": index},
        )
    original = [
        store.enqueue_outbox_event(
            topic=_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
            event_key=f"job-{index}:job_completed:{index + 1}",
            job_id=f"job-{index}",
            run_id=f"run-{index}",
            payload={"completed_event_id": index + 1},
        )
        for index in range(30)
    ]
    for index in range(130):
        store.enqueue_outbox_event(
            topic="control.search.hte_completed",
            event_key=f"search-after:{index}",
            job_id=f"search-after-{index}",
            run_id=f"search-after-run-{index}",
            payload={"completed_event_id": 1_000 + index},
        )
    watermark = store.get_outbox_topic_delivery_watermark(
        topic=_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC
    )
    search_watermark = store.get_outbox_topic_delivery_watermark(
        topic="control.search.hte_completed"
    )
    assert 0 < watermark < search_watermark
    first_page = store.list_pending_outbox_topic_delivery_page(
        topic=_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
        limit=25,
        through_sequence_id=watermark,
    )
    assert [row.event_id for _, row in first_page] == [row.event_id for row in original[:25]]

    arrival = store.enqueue_outbox_event(
        topic=_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
        event_key="arrival:job_completed:31",
        job_id="arrival",
        run_id="arrival-run",
        payload={"completed_event_id": 31},
    )
    last_sequence = first_page[-1][0]
    second_page = store.list_pending_outbox_topic_delivery_page(
        topic=_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
        limit=25,
        after_sequence_id=last_sequence,
        through_sequence_id=watermark,
    )
    assert [row.event_id for _, row in second_page] == [row.event_id for row in original[25:]]
    assert arrival.event_id not in {row.event_id for _, row in (*first_page, *second_page)}


def test_completed_hte_validity_intent_dedupes_only_identical_binding(tmp_path) -> None:
    """An unchanged replay reuses its intent; a changed binding cannot alias it."""
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite3")
    first = store.enqueue_outbox_event(
        topic=_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
        event_key="job-a:job_completed:17",
        job_id="job-a",
        run_id="run-a",
        payload={"completed_event_id": 17, "attempt": 1},
    )
    replay = store.enqueue_outbox_event(
        topic=_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
        event_key="job-a:job_completed:17",
        job_id="job-a",
        run_id="run-a",
        payload={"completed_event_id": 17, "attempt": 1},
    )
    assert replay.event_id == first.event_id
    with pytest.raises(ValueError, match="completed_hte_validity_outbox_immutable_conflict"):
        store.enqueue_outbox_event(
            topic=_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
            event_key="job-a:job_completed:17",
            job_id="job-a",
            run_id="run-a",
            payload={"completed_event_id": 17, "attempt": 2},
        )


def _completed_hte_validity_request(store: ControlPlaneStore, *, scoped: bool = True):
    """Build the wire request around a completed SQLite job and its creation scope."""
    from polisyos.core.contracts.control import DecisionValidityEventRequest
    from polisyos.core.contracts.decision_validity import (
        DecisionTriggerType,
        DecisionValidityStatus,
    )
    from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
    from tests.unit.runtime.http.test_control_plane_store import (
        _complete_execution_admission_job,
        _job_execution_scope,
    )

    job = _complete_execution_admission_job(
        store, execution_scope=_job_execution_scope() if scoped else None
    )
    terminal = store.get_job_terminal_source_event_record(job.job_id)
    assert job.run_id and terminal is not None and terminal.event_type == "job_completed"
    source_identity = {
        "source_run_id": job.run_id,
        "source_job_id": job.job_id,
        "source_attempt": terminal.payload["attempt"],
        "completed_event_id": terminal.event_id,
        "completed_event_payload_sha256": terminal.payload_sha256,
    }

    return DecisionValidityEventRequest(
        trigger_type=DecisionTriggerType.METRIC_INVALIDATION,
        status=DecisionValidityStatus.STALE,
        reason="completed_hte_source_owner_selection_updated",
        dependency_keys=[f"hte_completed_source_run:{job.run_id}"],
        source_ref=f"control-job-event:{job.job_id}:{terminal.event_id}:{terminal.payload_sha256}",
        dedupe_key=ControlPlaneService._completed_hte_source_invalidation_dedupe_key(
            **source_identity
        ),
        occurred_at=terminal.created_at,
        payload=source_identity,
    )


def _persisted_completed_hte_delivery(
    store: ControlPlaneStore, request, *, payload=None, run_id=None, event_key=None
):
    """Persist and reread one HTE validity outbox row through SQLite."""
    job_id = request.payload["source_job_id"]
    source_run_id = run_id or request.payload["source_run_id"]
    selected_payload = payload if payload is not None else request.model_dump(mode="json")
    row = store.enqueue_outbox_event(
        topic=_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
        event_key=event_key or f"{job_id}:job_completed:{request.payload['completed_event_id']}",
        job_id=job_id,
        run_id=source_run_id,
        payload=selected_payload,
    )
    delivery = store.get_outbox_topic_event(
        topic=_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
        event_key=row.event_key,
        job_id=job_id,
    )
    assert delivery is not None
    return delivery


def _deliver_with_owner_request(store, request, delivery):
    """Invoke the production outbox consumer with only its owned collaborators."""
    from types import SimpleNamespace

    from polisyos.core.security.tenant_context import (
        get_current_access_scope_or_none,
        get_current_cell_id,
        get_current_tenant_id_or_none,
    )
    from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService

    published = []

    def observe_publish(event, *, event_id, completed_hte_delivery):
        published.append(
            (
                event,
                event_id,
                completed_hte_delivery,
                get_current_tenant_id_or_none(),
                get_current_cell_id(),
                get_current_access_scope_or_none(),
            )
        )

    service = SimpleNamespace(
        _control_store=store,
        _completed_hte_source_validity_request=lambda *, job_id: request,
        _completed_hte_source_validity_event_id=(
            ControlPlaneService._completed_hte_source_validity_event_id
        ),
        publish_decision_validity_event=observe_publish,
    )
    delivered = ControlPlaneService._deliver_completed_hte_source_validity_outbox(
        service,
        delivery,
    )
    return delivered, published


def test_completed_hte_validity_reader_publishes_persisted_json_wire_request(
    tmp_path,
) -> None:
    """The wire request uses the completed job's scope and restores the caller's scope."""
    from polisyos.core.security import AccessScope, tenant_scope
    from polisyos.core.security.tenant_context import (
        get_current_access_scope_or_none,
        get_current_cell_id,
        get_current_tenant_id_or_none,
        reset_current_access_scope,
        set_current_access_scope,
    )
    from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService

    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite3")
    request = _completed_hte_validity_request(store)
    delivery = _persisted_completed_hte_delivery(store, request)
    assert delivery.payload["trigger_type"] == "metric_invalidation"
    assert delivery.payload["status"] == "stale"
    assert isinstance(delivery.payload["occurred_at"], str)

    caller = AccessScope.for_service(
        tenant_id="tenant-caller", cell_id="cell-caller", spiffe_id="spiffe://test/caller"
    )
    with tenant_scope(None, tenant_id=caller.tenant_id, cell_id=caller.cell_id):
        token = set_current_access_scope(caller)
        try:
            delivered, published = _deliver_with_owner_request(store, request, delivery)
            assert get_current_access_scope_or_none() is caller
            assert get_current_tenant_id_or_none() == caller.tenant_id
            assert get_current_cell_id() == caller.cell_id
        finally:
            reset_current_access_scope(token)

    assert delivered, store.get_outbox_event(delivery.event_id)
    assert published == [
        (
            request,
            ControlPlaneService._completed_hte_source_validity_event_id(
                dedupe_key=request.dedupe_key or ""
            ),
            True,
            "tenant-b",
            "cell-b",
            None,
        )
    ]
    persisted = store.get_outbox_event(delivery.event_id)
    assert persisted is not None
    assert persisted.state == "published"
    assert persisted.error_message is None


@pytest.mark.parametrize(
    ("variant", "expected_error"),
    [
        ("extra-field", "completed_hte_validity_outbox_payload_invalid"),
        ("invalid-enum", "completed_hte_validity_outbox_payload_invalid"),
        ("mixed-intake-arms", "completed_hte_validity_outbox_payload_invalid"),
        (
            "owner-payload-mismatch",
            "completed_hte_validity_outbox_payload_owner_mismatch",
        ),
        ("owner-run-mismatch", "completed_hte_validity_source_not_established"),
        ("event-key-mismatch", "completed_hte_validity_outbox_payload_owner_mismatch"),
        (
            "scope-missing",
            "completed_hte_validity_execution_scope_not_established",
        ),
    ],
)
def test_completed_hte_validity_reader_keeps_bad_or_unowned_rows_pending(
    tmp_path,
    variant,
    expected_error,
) -> None:
    """Malformed, mismatched, and unscoped rows cannot reach the publisher."""
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite3")
    request = _completed_hte_validity_request(store, scoped=variant != "scope-missing")
    payload = request.model_dump(mode="json")
    run_id = request.payload["source_run_id"]
    event_key = None
    if variant == "extra-field":
        payload["unexpected"] = "field"
    elif variant == "invalid-enum":
        payload["status"] = "publishable"
    elif variant == "mixed-intake-arms":
        payload["monitor_event_ref"] = {
            "artifact_id": f"sha256:{'b' * 64}",
            "kind": "core.test_artifact",
            "media_type": "application/json",
        }
    elif variant == "owner-payload-mismatch":
        payload["payload"]["source_run_id"] = "run-other"
    elif variant == "owner-run-mismatch":
        run_id = "run-other"
    elif variant == "event-key-mismatch":
        event_key = (
            f"{request.payload['source_job_id']}:job_completed:"
            f"{request.payload['completed_event_id'] + 1}"
        )
    delivery = _persisted_completed_hte_delivery(
        store,
        request,
        payload=payload,
        run_id=run_id,
        event_key=event_key,
    )

    delivered, published = _deliver_with_owner_request(store, request, delivery)

    assert delivered is False
    assert published == []
    persisted = store.get_outbox_event(delivery.event_id)
    assert persisted is not None
    assert persisted.state == "pending"
    assert persisted.attempt == 1
    assert persisted.error_message == expected_error
