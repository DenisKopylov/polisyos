"""Exercise durable HTE validity delivery from a real terminal source."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from polisyos.core.contracts.decision_validity import DecisionDependencyEvent
    from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
    from polisyos.runtime.http.services.control_plane_store import ControlOutboxRecord

pytestmark = pytest.mark.integration

_STOPPED_AFTER_FIRST_TARGET = 86
_STOPPED_BEFORE_ACK = 87
_STOPPED_AFTER_FIRST_EVALUATION = 88
_NOTIFICATION_TOPIC = "control.decision_validity.event_published"


def test_completed_hte_outboxes_reconcile_after_terminal_fence_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real completion defers outbox delivery until the execution fence releases."""
    _exercise_hte_terminal_fence(tmp_path, monkeypatch)


def _exercise_hte_terminal_fence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    interrupt_after_evaluation: bool = False,
) -> None:
    pytest.importorskip("econml", reason="portable HTE owner path requires EconML")

    from _helpers import runtime_http as runtime_http_helpers
    from _helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
    from _helpers.runtime_http import (
        _record_fixture_owner,
        build_runtime_api_env,
        close_runtime_api_env,
    )

    from polisyos.core.security.identity import PolicyOSRole
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.http.services.control_plane_store import (
        _COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
        ControlJobLeaseLostError,
    )
    from tests.unit.runtime.http.test_runtime_api_authz import (
        _AllowOPA,
        _build_secure_client,
        _claims,
        _fixture_bearer,
    )
    from tests.unit.runtime.http.test_search_hte_first_assessment_outbox import (
        _publish_complete_search_task,
        _put_v2_hte_source,
        _request_payload,
    )

    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={
            "repo_root": Path(runtime_http_helpers.__file__).resolve().parents[2],
        },
    )
    secure_client = None
    try:
        service = env["app"].state._control_service
        stop_embedded_control_worker(service)
        tenant_id = env["tenant_a"]
        secure_client, cell, provider = _build_secure_client(
            env,
            opa_client=_AllowOPA(),
            claims_by_token={},
            raise_server_exceptions=True,
        )
        secure_client.app.state.runtime_container.control_service = service
        secure_client.app.state._control_service = service
        cell_id = cell.cell_id
        bearer = _fixture_bearer("completed-hte-terminal-fence")
        provider.put_claim(
            bearer,
            _claims(
                tenant_id=tenant_id,
                cell_id=cell_id,
                jti="jwt-completed-hte-terminal-fence",
                roles=frozenset({PolicyOSRole.ANALYST}),
            ),
        )
        headers = {
            "Authorization": f"Bearer {bearer}",
            "X-Tenant-ID": tenant_id,
        }

        validity_delivery_contexts: list[tuple[str, str, int] | None] = []
        search_delivery_contexts: list[tuple[str, str, int] | None] = []
        published_validity_events: list[tuple[str | None, str | None, bool]] = []
        store = service._control_store
        original_validity_delivery = service._deliver_completed_hte_source_validity_outbox
        original_search_delivery = service._deliver_search_hte_completion_outbox
        original_publish = service.publish_decision_validity_event

        def observe_validity_delivery(delivery: Any) -> bool:
            validity_delivery_contexts.append(store._job_execution_fence.get())
            return original_validity_delivery(delivery)

        def observe_search_delivery(delivery: Any) -> bool:
            search_delivery_contexts.append(store._job_execution_fence.get())
            return original_search_delivery(delivery)

        def observe_publish(
            request: Any,
            *,
            request_id: str | None = None,
            event_id: str | None = None,
            completed_hte_delivery: bool = False,
        ) -> Any:
            published_validity_events.append((event_id, request.dedupe_key, completed_hte_delivery))
            return original_publish(
                request,
                request_id=request_id,
                event_id=event_id,
                completed_hte_delivery=completed_hte_delivery,
            )

        monkeypatch.setattr(
            service,
            "_deliver_completed_hte_source_validity_outbox",
            observe_validity_delivery,
        )
        monkeypatch.setattr(
            service,
            "_deliver_search_hte_completion_outbox",
            observe_search_delivery,
        )
        monkeypatch.setattr(service, "publish_decision_validity_event", observe_publish)

        search_store = service._require_search_uncertainty_store()
        run_id = "run-terminal-fence"
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            source_ref = _put_v2_hte_source(
                service._artifact_store,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            _record_fixture_owner(
                service._artifact_store,
                source_ref,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            search_state, ticket_id, binding_ref = _publish_complete_search_task(
                store=search_store,
                service=service,
                source_ref=source_ref,
                tenant_id=tenant_id,
                cell_id=cell_id,
                run_id=run_id,
            )
            initial_snapshot = search_state.read_current_snapshot(ticket_id)
        assert initial_snapshot is not None
        assert initial_snapshot.resolved_projection is not None
        assert initial_snapshot.resolved_projection.selected_unassessed_observations

        from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
        from polisyos.foundry.methods.selection.history import SelectionHistoryStore

        history = SelectionHistoryStore(
            persist_path=tmp_path / "selection-history" / "executions.jsonl",
            auto_persist=True,
        )
        monkeypatch.setattr(
            MethodDispatcher,
            "_instance",
            MethodDispatcher(runtime_history=history),
        )

        response = secure_client.post(
            "/api/v1/control/runs",
            json=_request_payload(source_ref, binding_ref),
            headers={**headers, "Idempotency-Key": "completed-hte-terminal-fence"},
        )
        assert response.status_code == 200, response.text
        accepted = response.json()
        job_id = accepted["job_id"]
        source_run_id = accepted["run_id"]

        assert (
            dispatch_one_control_job(
                store=store,
                handler=service._process_control_job,
                expected_job_id=job_id,
            )
            == job_id
        )

        completed = store.get_job(job_id)
        assert completed is not None and completed.state == "completed", (
            f"state={getattr(completed, 'state', None)!r}; "
            f"error={getattr(completed, 'error_message', None)!r}"
        )
        assert completed.run_id == source_run_id
        selection = completed.method_execution_selection
        assert isinstance(selection, Mapping)
        assert selection["method_version"] == "2.0.0"
        selected_hte = selection.get("hte")
        assert isinstance(selected_hte, Mapping)
        assert selected_hte.get("search_uncertainty_task_binding_ref") is not None

        completed_event = store.get_job_terminal_source_event_record(job_id)
        assert completed_event is not None
        assert completed_event.event_type == "job_completed"
        assert completed_event.payload["attempt"] == completed.attempt
        validity_delivery = store.get_outbox_topic_event(
            topic=_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
            event_key=f"{job_id}:job_completed:{completed_event.event_id}",
            job_id=job_id,
        )
        search_delivery = store.get_search_hte_completion_outbox_event(
            job_id=job_id,
            completed_event_id=completed_event.event_id,
        )
        assert validity_delivery is not None and validity_delivery.state == "pending"
        assert search_delivery is not None and search_delivery.state == "pending"
        assert validity_delivery.run_id == source_run_id
        assert search_delivery.run_id == source_run_id
        assert validity_delivery_contexts == []
        assert search_delivery_contexts == []
        assert published_validity_events == []

        # Terminal completion revokes the worker attempt. Maintenance cannot
        # reacquire a stale execution fence to publish either outbox.
        with (
            pytest.raises(ControlJobLeaseLostError),
            store.job_execution_fence(
                job_id=job_id,
                worker_id=completed_event.payload["lease_owner"],
                attempt=completed_event.payload["attempt"],
            ),
        ):
            pytest.fail("a terminal attempt must not regain its execution fence")

        if interrupt_after_evaluation:
            _interrupt_after_first_evaluation(
                service,
                monkeypatch,
                tmp_path,
                delivery=validity_delivery,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            pytest.fail("delivery returned before the selected evaluation was retained")

        assert service.reconcile_pending_completed_hte_source_validity_events() == 1
        assert validity_delivery_contexts == [None]
        assert search_delivery_contexts == []
        assert len(published_validity_events) == 1
        assert published_validity_events[0][1:] == (validity_delivery.payload["dedupe_key"], True)

        published_validity = store.get_outbox_event(validity_delivery.event_id)
        assert published_validity is not None and published_validity.state == "published"
        published_search = store.get_outbox_event(search_delivery.event_id)
        assert published_search is not None and published_search.state == "pending"
        assert published_validity.attempt == 1

        assert service.reconcile_pending_completed_hte_source_validity_events() == 0
        assert validity_delivery_contexts == [None]
        assert search_delivery_contexts == []
        assert len(published_validity_events) == 1
    finally:
        if secure_client is not None:
            secure_client.close()
        close_runtime_api_env(env)


def _publish_hte_dependent_packets(
    service: ControlPlaneService,
    *,
    tenant_id: str,
    cell_id: str,
    delivery: ControlOutboxRecord,
) -> list[str]:
    """Produce and register two distinct DecisionPacket lineages through the real node."""
    from polisyos.core.artifacts import ensure_ir_artifact_store
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.artifacts.store import PutOptions
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.ir.governance.policy_spec import PolicySpec
    from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
    from polisyos.ir.model_layer.model_spec import ModelSpec
    from polisyos.ir.trinity import TrinityBundle
    from polisyos.ir.trinity.loaders import persist_trinity_bundle_artifact
    from polisyos.scientist.nodes.builtins.decide.decision_packet.builder import (
        BuildDecisionPacketNode,
    )
    from polisyos.scientist.nodes.builtins.state_keys import (
        INPUT_DATA_SNAPSHOT_REF,
        INPUT_REGISTRY_BUNDLE_REF,
        INPUT_TRINITY_BUNDLE_REF,
    )
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.state import ExperimentState

    artifact_store = service._artifact_store
    validity = service._decision_validity_service
    source = delivery.payload["payload"]
    packet_refs = []
    lineages = set()
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        registry_ref = build_default_registry_bundle(
            artifact_store, return_selected_profile=True
        ).bundle_ref
        state_ref = artifact_store.put_json(
            {"state": {}}, PutOptions(kind="foundry.state_snapshot", media_type="application/json")
        )
        snapshot_ref = artifact_store.put_json(
            {"data_ref": state_ref.model_dump(mode="json")},
            PutOptions(kind="fabric.data_snapshot", media_type="application/json"),
        )
        for run_id in ("hte_delivery_first_lineage", "hte_delivery_second_lineage"):
            trinity = TrinityBundle(
                problem_frame=ProblemFrame(problem_id=run_id, domain=ProblemDomain.FISCAL),
                policy_spec=PolicySpec(policy_id=run_id),
                model_spec=ModelSpec(
                    model_id=run_id,
                    data_snapshot_ref=str(snapshot_ref.artifact_id),
                    registry_bundle_ref=str(registry_ref.artifact_id),
                ),
            )
            selected_trinity = persist_trinity_bundle_artifact(
                ensure_ir_artifact_store(artifact_store), trinity
            )
            trinity_ref = ArtifactRef.model_validate(
                selected_trinity.model_dump(mode="json"), strict=True
            )
            run = RunContext.start(
                store=artifact_store,
                registry_bundle=registry_ref,
                run_id=run_id,
                run_dir=service._core_runs_root / run_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            execution = ExecutionContext(
                store=artifact_store,
                run=run,
                logger=logging.getLogger(__name__),
                completed_method_hte_selection_owner=service,
            )
            experiment = ExperimentState(
                run_id=run_id,
                inputs={
                    INPUT_TRINITY_BUNDLE_REF: trinity_ref,
                    INPUT_REGISTRY_BUNDLE_REF: registry_ref,
                    INPUT_DATA_SNAPSHOT_REF: snapshot_ref,
                },
                params={"random_seed": 41, "completed_hte_source_run_id": delivery.run_id},
            )
            outcome = BuildDecisionPacketNode().execute(execution, experiment)
            assert outcome.status == "ok", outcome.error
            packet = outcome.artifacts[0]
            run.add_output(packet)
            run.finalize(status="completed")
            packet_ref = str(packet.artifact_id)
            packet_state = validity._state.load_packet(packet_ref)
            assert packet_state is not None
            assert packet_state.decision_lineage_key not in lineages
            assert not packet_state.hte_transition_evaluations
            lineages.add(packet_state.decision_lineage_key)

            basis = validity._load_packet_payload(packet_ref)["decision_validity_envelope"][
                "data_basis"
            ]["summary"]
            assert basis["completed_hte_source_status"] == "selected"
            assert basis["completed_hte_source_run_id"] == delivery.run_id
            assert basis["completed_hte_source_job_id"] == delivery.job_id
            assert basis["completed_hte_source_attempt"] == source["source_attempt"]
            assert basis["completed_hte_completion_event_id"] == source["completed_event_id"]
            assert (
                basis["completed_hte_completion_event_payload_sha256"]
                == source["completed_event_payload_sha256"]
            )
            packet_refs.append(packet_ref)
    return sorted(packet_refs)


def _packet_state_digest(service: ControlPlaneService, packet_ref: str) -> str:
    state = service._decision_validity_service._state
    return hashlib.sha256(state._packet_path(packet_ref).read_bytes()).hexdigest()


def _interrupt_after_first_evaluation(
    service: ControlPlaneService,
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    *,
    delivery: ControlOutboxRecord,
    tenant_id: str,
    cell_id: str,
) -> None:
    from polisyos.core.security.tenant_context import clear_tenant_context, tenant_scope

    targets = _publish_hte_dependent_packets(
        service, tenant_id=tenant_id, cell_id=cell_id, delivery=delivery
    )
    validity = service._decision_validity_service
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        original = validity._state.load_packet(targets[0])
    assert original is not None and original.current_status.value != "stale"
    (root / "expected-delivery.json").write_text(
        json.dumps(
            {
                "origin_id": delivery.event_id,
                "tenant_id": tenant_id,
                "cell_id": cell_id,
                "targets": targets,
                "first_original_status": original.current_status.value,
                "second_initial_state": _packet_state_digest(service, targets[1]),
            }
        ),
        encoding="utf-8",
    )
    persist_evaluation = validity._persist_evaluation
    reached: list[str] = []

    def stop_after_selection(**kwargs: Any) -> Any:
        selected_ref = persist_evaluation(**kwargs)
        selection = kwargs.get("hte_target")
        if selection is None:
            return selected_ref
        packet_ref = kwargs["packet_ref"]
        reached.append(packet_ref)
        assert reached == targets[:1]
        event = selection.event
        state = validity._state.load_packet(packet_ref)
        assert state is not None
        assert state.current_status.value == "stale"
        assert state.hte_transition_evaluations[event.event_id] == selected_ref
        assert not any(
            row.triggered_by_event_id == event.event_id for row in state.transition_history
        )
        pending = state.hte_pending_transitions[event.event_id]
        assert pending.previous_status == original.current_status
        assert pending.current_status.value == "stale"
        assert _read_notifications(service, event.dedupe_key) == []
        (root / "selected-before-exit.json").write_text(
            json.dumps(
                {
                    "ref": selected_ref.model_dump(mode="json"),
                    "evaluation_sha256": hashlib.sha256(
                        service._artifact_store.get_bytes(selected_ref)
                    ).hexdigest(),
                    "pending_transition": pending.model_dump(mode="json"),
                }
            ),
            encoding="utf-8",
        )
        os._exit(_STOPPED_AFTER_FIRST_EVALUATION)

    monkeypatch.setattr(validity, "_persist_evaluation", stop_after_selection)
    with clear_tenant_context():
        assert service.reconcile_pending_completed_hte_source_validity_events() == 0
    pending = service._control_store.get_outbox_event(delivery.event_id)
    pytest.fail(f"selection interruption was not reached: targets={reached}, origin={pending}")


def _completed_target_receipt(
    service: ControlPlaneService,
    packet_ref: str,
    event: DecisionDependencyEvent,
    *,
    tenant_id: str,
    cell_id: str,
) -> dict[str, Any]:
    from polisyos.core.security.tenant_context import tenant_scope

    validity = service._decision_validity_service
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        state = validity._state.load_packet(packet_ref)
        assert state is not None
        assert [
            row.event_id for row in state.lifecycle_events if row.event_id == event.event_id
        ] == [event.event_id]
        assert (
            len([row for row in state.lifecycle_jobs if row.trigger_event_id == event.event_id])
            == 1
        )
        selected = state.hte_transition_evaluations[event.event_id]
        assert selected.manifest_profile_sha256 is not None
        assert event.event_id not in state.hte_pending_transitions
        [transition] = [
            row for row in state.transition_history if row.triggered_by_event_id == event.event_id
        ]
        evaluation = validity._read_completed_hte_target(packet_ref=packet_ref, event=event)
        assert evaluation is not None and evaluation.status.value == "stale"
        evaluation_bytes = service._artifact_store.get_bytes(selected)
    return {
        "state": _packet_state_digest(service, packet_ref),
        "evaluation": str(selected.artifact_id),
        "profile": selected.manifest_profile_sha256,
        "evaluation_sha256": hashlib.sha256(evaluation_bytes).hexdigest(),
        "transition": transition.model_dump(mode="json"),
    }


def _read_notifications(service: ControlPlaneService, dedupe_key: str) -> list[ControlOutboxRecord]:
    rows = service._control_store.list_outbox_events(state=None, limit=100)
    assert len(rows) < 100
    return [row for row in rows if row.topic == _NOTIFICATION_TOPIC and row.event_key == dedupe_key]


def _resume_interrupted_hte_delivery(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    stage: str,
) -> None:
    from fastapi.testclient import TestClient

    from polisyos.core.security.tenant_context import get_current_tenant_id_or_none, tenant_scope
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.container import resolve_control_service

    case = json.loads((root / "expected-delivery.json").read_text(encoding="utf-8"))
    cas_root = root / ".polisyos"
    app = create_runtime_api_app(
        cas_root=cas_root, core_runs_root=cas_root / "runs", allow_fixture_identity=True
    )
    before_ack_path = root / "completed-before-ack.json"
    with TestClient(app):
        service = resolve_control_service(app)
        assert service is not None and service._worker is None
        assert get_current_tenant_id_or_none() is None
        store = service._control_store
        origin = store.get_outbox_event(case["origin_id"])
        assert origin is not None and origin.state == "pending" and origin.attempt == 0
        assert origin.job_id is not None
        terminal = store.get_job_terminal_source_event_record(origin.job_id)
        assert terminal is not None and terminal.event_type == "job_completed"
        source = origin.payload["payload"]
        assert source["completed_event_id"] == terminal.event_id
        assert source["completed_event_payload_sha256"] == terminal.payload_sha256
        assert source["source_attempt"] == terminal.payload["attempt"]

        validity = service._decision_validity_service
        dedupe_key = origin.payload["dedupe_key"]
        with tenant_scope(None, tenant_id=case["tenant_id"], cell_id=case["cell_id"]):
            application = validity._state.load_completed_hte_application(dedupe_key)
        assert application is not None and application.packet_refs == tuple(case["targets"])
        event = application.event
        assert event.event_id == service._completed_hte_source_validity_event_id(
            dedupe_key=dedupe_key
        )
        assert event.payload == source
        assert event.source_ref == origin.payload["source_ref"]
        first, second = application.packet_refs
        selected_before_exit = json.loads(
            (root / "selected-before-exit.json").read_text(encoding="utf-8")
        )

        def receipt(packet_ref: str) -> dict[str, str]:
            return _completed_target_receipt(
                service,
                packet_ref,
                event,
                tenant_id=case["tenant_id"],
                cell_id=case["cell_id"],
            )

        def complete_outcome() -> dict[str, Any]:
            notifications = _read_notifications(service, dedupe_key)
            assert len(notifications) == 1
            notification = notifications[0]
            assert notification.payload["event_id"] == event.event_id
            assert notification.payload["affected_packets"] == case["targets"]
            assert notification.payload["affected_statuses"] == {"stale": 2}
            return {
                "notification_id": notification.event_id,
                "notification_payload": notification.payload,
                "receipts": [receipt(first), receipt(second)],
            }

        original_apply = validity._apply_event_to_packet
        reapplied: list[str] = []

        def observe_target_apply(
            *, packet_ref: str, event: DecisionDependencyEvent, bind_hte_evaluation: bool = False
        ) -> Any:
            reapplied.append(packet_ref)
            if stage == "after-first-target":
                assert packet_ref == second and reapplied == [second]
                first_receipt = receipt(first)
                assert first_receipt["evaluation"] == selected_before_exit["ref"]["artifact_id"]
                assert (
                    first_receipt["profile"]
                    == selected_before_exit["ref"]["manifest_profile_sha256"]
                )
                assert (
                    first_receipt["evaluation_sha256"] == selected_before_exit["evaluation_sha256"]
                )
                assert first_receipt["transition"] == selected_before_exit["pending_transition"]
                assert (
                    first_receipt["transition"]["previous_status"] == case["first_original_status"]
                )
                assert store.get_outbox_event(origin.event_id) == origin
                assert _read_notifications(service, dedupe_key) == []
                assert _packet_state_digest(service, second) == case["second_initial_state"]
                (root / "first-recovered-before-second.json").write_text(
                    json.dumps(first_receipt), encoding="utf-8"
                )
                os._exit(_STOPPED_AFTER_FIRST_TARGET)
            return original_apply(
                packet_ref=packet_ref, event=event, bind_hte_evaluation=bind_hte_evaluation
            )

        monkeypatch.setattr(validity, "_apply_event_to_packet", observe_target_apply)
        if stage == "after-first-target":
            with tenant_scope(None, tenant_id=case["tenant_id"], cell_id=case["cell_id"]):
                first_pending = validity._state.load_packet(first)
                assert first_pending is not None
                assert event.event_id in first_pending.hte_pending_transitions
            assert service.reconcile_pending_completed_hte_source_validity_events() == 0
            pytest.fail("delivery returned before the first recovered target")
        if stage == "before-ack":
            first_receipt = receipt(first)
            assert _packet_state_digest(service, second) == case["second_initial_state"]
            assert _read_notifications(service, dedupe_key) == []

            def stop_at_ack(*, event_id: str) -> None:
                assert event_id == origin.event_id
                assert reapplied == [second]
                assert store.get_outbox_event(origin.event_id) == origin
                snapshot = complete_outcome()
                assert snapshot["receipts"][0] == first_receipt
                before_ack_path.write_text(json.dumps(snapshot), encoding="utf-8")
                os._exit(_STOPPED_BEFORE_ACK)

            monkeypatch.setattr(store, "mark_outbox_published", stop_at_ack)
            assert service.reconcile_pending_completed_hte_source_validity_events() == 0
            pytest.fail("delivery returned before the origin acknowledgement")

        expected = json.loads(before_ack_path.read_text(encoding="utf-8"))
        assert complete_outcome() == expected
        assert service.reconcile_pending_completed_hte_source_validity_events() == 1
        published = store.get_outbox_event(origin.event_id)
        assert published is not None and published.state == "published"
        assert published.event_key == origin.event_key and published.payload == origin.payload
        assert published.attempt == 1 and published.error_message is None
        assert service.reconcile_pending_completed_hte_source_validity_events() == 0
        assert store.get_outbox_event(origin.event_id) == published
        assert store.get_job_terminal_source_event_record(origin.job_id) == terminal
        assert reapplied == []
        assert complete_outcome() == expected


def test_completed_hte_recovers_each_target_and_ack_across_process_exit(tmp_path: Path) -> None:
    """Retry the chosen evaluation, each completed target and the aggregate acknowledgement."""
    if importlib.util.find_spec("econml") is None:
        pytest.skip("portable HTE owner path requires EconML")
    product = Path(__file__).resolve().parents[4]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        str(path) for path in (product / "src", product, product / "tests")
    )
    env["POLISYOS_EXECUTION_PROFILE"] = "dev"
    env["POLISYOS_CONTROL_STATE_STORE_BACKEND"] = "sqlite"
    env["POLISYOS_CONTROL_SQLITE_PATH"] = str(tmp_path / ".polisyos" / "control_plane.sqlite3")
    stages = (
        ("after-first-evaluation", "embedded", _STOPPED_AFTER_FIRST_EVALUATION),
        ("after-first-target", "external", _STOPPED_AFTER_FIRST_TARGET),
        ("before-ack", "external", _STOPPED_BEFORE_ACK),
        ("replay-ack", "external", 0),
    )
    for stage, worker_backend, expected_exit in stages:
        env["POLISYOS_CONTROL_WORKER_BACKEND"] = worker_backend
        completed = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "tests.unit.runtime.http.test_completed_hte_validity_terminal_fence",
                stage,
                str(tmp_path),
            ],
            cwd=product,
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        assert completed.returncode == expected_exit, (
            f"{stage} exited {completed.returncode}\n{completed.stdout}\n{completed.stderr}"
        )


if __name__ == "__main__":
    stage_name, output_root = sys.argv[1:]
    with pytest.MonkeyPatch.context() as patch:
        if stage_name == "after-first-evaluation":
            _exercise_hte_terminal_fence(Path(output_root), patch, interrupt_after_evaluation=True)
        else:
            assert stage_name in {"after-first-target", "before-ack", "replay-ack"}
            _resume_interrupted_hte_delivery(Path(output_root), patch, stage=stage_name)
