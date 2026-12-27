from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Any

import pytest

from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from polisyos.runtime.http.services.run_operation_idempotency import RuntimeOperationIntentKey


def _key() -> RuntimeOperationIntentKey:
    return RuntimeOperationIntentKey(
        purpose="run.world_feedback.v1",
        tenant_id="tenant-a",
        cell_id="cell-a",
        actor_subject_sha256=hashlib.sha256(b"analyst-a").hexdigest(),
        run_id="run-a",
        intent_id="intent-a",
        body_sha256=hashlib.sha256(b"request-a").hexdigest(),
    )


def _store(tmp_path) -> ControlPlaneStore:
    return ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control-plane.sqlite3")


def test_outbox_operation_completion_commits_once_and_reopens_exact_event(tmp_path) -> None:
    store = _store(tmp_path)
    key = _key()
    owner = store.begin_runtime_operation_intent(key)
    assert owner.owner_token is not None
    payload = {"comparison_ref": "sha256:" + "a" * 64, "candidate_only": True}
    result_ref_json = '{"artifact_id":"sha256:' + "b" * 64 + '"}'

    completed = store.complete_runtime_operation_intent_with_outbox(
        key=key,
        owner_token=owner.owner_token,
        result_ref_json=result_ref_json,
        topic="control.world_feedback.completed",
        event_key="feedback-a",
        payload=payload,
    )

    reopened = _store(tmp_path)
    prior_event = reopened._get_outbox_event_by_key(
        topic="control.world_feedback.completed", event_key="feedback-a"
    )
    assert completed.status == "completed"
    assert prior_event is not None
    assert completed.event_id == prior_event.event_id
    assert prior_event.run_id == key.run_id
    assert prior_event.payload == payload
    assert reopened.get_runtime_operation_intent(key).record == completed

    retry_owner = "retry" + "-owner-token"
    replayed = reopened.complete_runtime_operation_intent_with_outbox(
        key=key,
        owner_token=retry_owner,
        result_ref_json=result_ref_json,
        topic="control.world_feedback.completed",
        event_key="feedback-a",
        payload=payload,
    )
    assert replayed == completed
    assert len(reopened.list_outbox_events(state=None, limit=20)) == 1

    with pytest.raises(RuntimeError, match="outbox association changed"):
        reopened.complete_runtime_operation_intent_with_outbox(
            key=key,
            owner_token=retry_owner,
            result_ref_json=result_ref_json,
            topic="control.world_feedback.completed",
            event_key="feedback-a",
            payload={**payload, "candidate_only": False},
        )


def test_outbox_operation_completion_rolls_back_if_intent_completion_fails(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    key = _key()
    owner = store.begin_runtime_operation_intent(key)
    assert owner.owner_token is not None
    complete = store.complete_runtime_operation_intent_with_observation

    def fail_after_inner_completion(**kwargs: Any):
        complete(**kwargs)
        raise RuntimeError("interrupt before transaction commit")

    monkeypatch.setattr(
        store, "complete_runtime_operation_intent_with_observation", fail_after_inner_completion
    )
    with pytest.raises(RuntimeError, match="interrupt before transaction commit"):
        store.complete_runtime_operation_intent_with_outbox(
            key=key,
            owner_token=owner.owner_token,
            result_ref_json='{"artifact_id":"sha256:' + "b" * 64 + '"}',
            topic="control.world_feedback.completed",
            event_key="feedback-a",
            payload={"candidate_only": True},
        )

    reopened = _store(tmp_path)
    assert reopened.get_runtime_operation_intent(key).status == "pending"
    assert (
        reopened._get_outbox_event_by_key(
            topic="control.world_feedback.completed", event_key="feedback-a"
        )
        is None
    )


def test_outbox_operation_completion_rejects_stale_owner_and_prior_unowned_event(tmp_path) -> None:
    store = _store(tmp_path)
    key = _key()
    owner = store.begin_runtime_operation_intent(key)
    assert owner.owner_token is not None
    args = {
        "key": key,
        "result_ref_json": '{"artifact_id":"sha256:' + "b" * 64 + '"}',
        "topic": "control.world_feedback.completed",
        "event_key": "feedback-a",
        "payload": {"candidate_only": True},
    }

    stale_owner = "stale" + "-owner-token"
    with pytest.raises(RuntimeError, match="not owned"):
        store.complete_runtime_operation_intent_with_outbox(**args, owner_token=stale_owner)
    assert store.get_runtime_operation_intent(key).status == "pending"
    assert store._get_outbox_event_by_key(topic=args["topic"], event_key=args["event_key"]) is None

    prior = store.enqueue_outbox_event(
        topic=args["topic"],
        event_key=args["event_key"],
        run_id=key.run_id,
        payload={"candidate_only": "different prior event"},
    )
    with pytest.raises(RuntimeError, match="already exists without its owner"):
        store.complete_runtime_operation_intent_with_outbox(**args, owner_token=owner.owner_token)
    assert store.get_runtime_operation_intent(key).status == "pending"
    assert store._get_outbox_event_by_key(topic=args["topic"], event_key=args["event_key"]) == prior


def test_outbox_operation_completion_does_not_recreate_missing_completed_event(tmp_path) -> None:
    store = _store(tmp_path)
    key = _key()
    owner = store.begin_runtime_operation_intent(key)
    assert owner.owner_token is not None
    arguments = {
        "key": key,
        "owner_token": owner.owner_token,
        "result_ref_json": '{"artifact_id":"sha256:' + "b" * 64 + '"}',
        "topic": "control.world_feedback.completed",
        "event_key": "feedback-a",
        "payload": {"candidate_only": True},
    }
    store.complete_runtime_operation_intent_with_outbox(**arguments)
    store._execute(
        "DELETE FROM control_outbox_events WHERE topic = ? AND event_key = ?",
        (arguments["topic"], arguments["event_key"]),
    )

    with pytest.raises(RuntimeError, match="outbox association changed"):
        store.complete_runtime_operation_intent_with_outbox(**arguments)
    assert (
        store._get_outbox_event_by_key(topic=arguments["topic"], event_key=arguments["event_key"])
        is None
    )


def test_outbox_operation_completion_rejects_changed_run_in_route_scope(tmp_path) -> None:
    store = _store(tmp_path)
    key = replace(_key(), scope_kind="route", scope_id="control.runs.nl")
    owner = store.begin_runtime_operation_intent(key)
    assert owner.owner_token is not None

    with pytest.raises(RuntimeError, match="request binding changed"):
        store.complete_runtime_operation_intent_with_outbox(
            key=replace(key, run_id="run-b"),
            owner_token=owner.owner_token,
            result_ref_json='{"artifact_id":"sha256:' + "b" * 64 + '"}',
            topic="control.world_feedback.completed",
            event_key="feedback-a",
            payload={"candidate_only": True},
        )
    assert store.get_runtime_operation_intent(key).status == "pending"
    assert (
        store._get_outbox_event_by_key(
            topic="control.world_feedback.completed", event_key="feedback-a"
        )
        is None
    )
