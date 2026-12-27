"""Exercise the selected workflow launch intent through fresh secured Runtime apps."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

_KEY = "selected-workflow-origin"
_PENDING_KEY = "selected-workflow-unresolved"
_LATE_KEY = "selected-workflow-reply-withheld"
_LEGACY_KEY = "selected-workflow-legacy"
_RECIPIENT_B_KEY = "selected-workflow-recipient-b"
_RECIPIENT_A = "synthetic-recipient-A"
_RECIPIENT_B = "synthetic-recipient-B"
_PATH = "/api/v1/control/runs"
_TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
_OTHER_TENANT = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
_CELL = "018f47a0-0000-7000-8000-000000000001"
_COMMITTED_WITHOUT_REPLY = 73
_OWNER_ROW_QUERIES = {
    "jobs": "SELECT * FROM control_jobs",
    "progress": "SELECT * FROM control_job_progress",
    "events": "SELECT * FROM control_job_events",
    "outbox": "SELECT * FROM control_outbox_events",
    "diagnostics": "SELECT * FROM control_diagnostic_events",
    "intents": "SELECT * FROM runtime_operation_intents",
}


def _snapshot(sqlite_path: Path) -> dict[str, Any]:
    with closing(sqlite3.connect(sqlite_path)) as connection:
        connection.execute("BEGIN")
        return {
            "jobs": connection.execute(
                "SELECT job_id, run_id, attempt FROM control_jobs ORDER BY job_id"
            ).fetchall(),
            "creation": connection.execute(
                "SELECT event_id, job_id FROM control_job_events "
                "WHERE event_type = 'job_created' ORDER BY event_id"
            ).fetchall(),
            "outbox": connection.execute(
                "SELECT event_id, job_id FROM control_outbox_events "
                "WHERE topic = 'control.job.created' ORDER BY event_id"
            ).fetchall(),
            "intent": connection.execute(
                "SELECT run_id, state, event_id FROM runtime_operation_intents ORDER BY run_id"
            ).fetchall(),
            "diagnostics": connection.execute(
                "SELECT job_id, event_type, event_id FROM control_diagnostic_events ORDER BY row_id"
            ).fetchall(),
            # Compare every owner column while retaining only digests of the full rows.
            "row_digests": {
                name: sorted(
                    hashlib.sha256(repr(row).encode("utf-8")).hexdigest()
                    for row in connection.execute(query)
                )
                for name, query in _OWNER_ROW_QUERIES.items()
            },
        }


def _wait_for_marker(marker: Path, *, process: subprocess.Popen[bytes] | None = None) -> None:
    deadline = time.monotonic() + 90
    while not marker.exists():
        if (process is not None and process.poll() is not None) or time.monotonic() >= deadline:
            raise AssertionError(f"Runtime did not reach {marker.name}")
        time.sleep(0.05)


@contextmanager
def _runtime_process(root: Path, phase: str) -> Iterator[subprocess.Popen[bytes]]:
    repo_root = Path(__file__).resolve().parents[4]
    with (
        (root / f"{phase}.log").open("wb") as output,
        subprocess.Popen(
            [sys.executable, "-B", str(Path(__file__).resolve()), str(root), phase],
            cwd=repo_root,
            env={
                **os.environ,
                "PYTHONPATH": os.pathsep.join(
                    map(str, (repo_root / "src", repo_root, repo_root / "tests"))
                ),
            },
            stdout=output,
            stderr=subprocess.STDOUT,
        ) as process,
    ):
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()


def _assert_worker_exit(
    process: subprocess.Popen[bytes], root: Path, phase: str, *, exit_code: int = 0
) -> None:
    assert process.wait(timeout=150) == exit_code, (root / f"{phase}.log").read_text(
        encoding="utf-8"
    )[-6000:]


def _exercise_worker(root: Path, phase: str) -> None:
    import pytest

    from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
    from polisyos.core.contracts.control import WorkflowRunRequest
    from polisyos.core.security import tenant_scope
    from polisyos.core.security.cell import CellSpec, CellTier
    from polisyos.core.security.identity import PolicyOSRole
    from tests.unit.runtime.http.test_runtime_api_authz import (
        _AllowOPA,
        _build_secure_client,
        _claims,
        _fixture_bearer,
    )

    db = root / "control.sqlite3"
    cas = root / "cas"
    repo_root = Path(__file__).resolve().parents[4]
    os.environ.update(
        POLISYOS_EXECUTION_PROFILE="dev",
        POLISYOS_CONTROL_WORKER_BACKEND="external",
        POLISYOS_CONTROL_STATE_STORE_BACKEND="sqlite",
        POLISYOS_CONTROL_SQLITE_PATH=str(db),
        POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE="1",
        POLISYOS_RUNTIME_WRITE_RATE_LIMIT="12",
        POLISYOS_CACHE_HOME=str(root / "cache"),
    )
    fixture = {"tenant_a": _TENANT, "tenant_b": _OTHER_TENANT, "cas_root": cas}
    cell_spec = CellSpec(
        cell_id=_CELL, tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=50
    )
    bearer = _fixture_bearer("workflow-durable-intent")
    client, cell, provider = _build_secure_client(
        fixture,
        opa_client=_AllowOPA(),
        claims_by_token={},
        raise_server_exceptions=False,
        repo_root=repo_root,
        cell_spec=cell_spec,
    )
    provider.put_claim(
        bearer,
        _claims(
            tenant_id=_TENANT,
            cell_id=cell.cell_id,
            jti="jwt-workflow-durable-intent",
            roles=frozenset({PolicyOSRole.ADMIN}),
        ),
    )
    scope_headers = {"Authorization": f"Bearer {bearer}", "X-Tenant-ID": _TENANT}
    body_path = root / "ordinary-workflow-body.json"
    if phase == "producer":
        store = FileSystemCAS(cas)
        ref = store.put_json(
            {"data": "ordinary-workflow"},
            PutOptions(kind="test.root", media_type="application/json"),
        )
        artifact_id = str(ref.artifact_id)
        store.record_artifact_owner(artifact_id, tenant_id=_TENANT, cell_id=_CELL, writer="test")
        body_path.write_text(
            json.dumps(
                {
                    "data_source": {"data_snapshot_ref": artifact_id},
                    "params": {"recipient": _RECIPIENT_A},
                }
            ),
            encoding="utf-8",
        )
    body = json.loads(body_path.read_text(encoding="utf-8"))
    legacy_request_bytes = body_path.read_bytes()
    assert b'"data_view_request_ref"' not in legacy_request_bytes
    parsed_legacy_request = WorkflowRunRequest.model_validate_json(legacy_request_bytes)
    assert parsed_legacy_request.data_source is not None
    assert "data_view_request_ref" not in parsed_legacy_request.data_source.model_fields_set
    assert (
        "data_view_request_ref" not in parsed_legacy_request.model_dump(mode="json")["data_source"]
    )
    changed_recipient_bytes = legacy_request_bytes.replace(
        _RECIPIENT_A.encode("ascii"), _RECIPIENT_B.encode("ascii"), 1
    )
    assert changed_recipient_bytes != legacy_request_bytes
    reply_path = root / "committed-before-reply.json"
    output_path = root / f"{phase}.json"
    changed_body = {**body, "params": {"local_label": "changed intent"}}
    changed_recipient_body = {
        **body,
        "params": {**body["params"], "recipient": _RECIPIENT_B},
    }

    def launch(
        key: str,
        request_body: dict[str, Any] | None = None,
        *,
        raw_body: bytes | None = None,
        legacy_header: bool = False,
    ):
        key_header = "X-Idempotency-Key" if legacy_header else "Idempotency-Key"
        headers = {**scope_headers, key_header: key}
        if raw_body is not None:
            return client.post(
                _PATH,
                content=raw_body,
                headers={**headers, "Content-Type": "application/json"},
            )
        return client.post(
            _PATH,
            json=body if request_body is None else request_body,
            headers=headers,
        )

    if phase == "contender":
        with client:
            before = _snapshot(db)
            pending = launch(_LATE_KEY)
            assert pending.status_code == 409, pending.text
            assert pending.json()["code"] == "workflow_launch_intent_unresolved"
            changed = launch(_LATE_KEY, changed_body)
            assert changed.status_code == 409, changed.text
            assert changed.json()["code"] == "workflow_launch_intent_body_conflict"
            output = {
                "pid": os.getpid(),
                "before": before,
                "owner": _snapshot(db),
                "outcomes": {
                    "same": [pending.status_code, pending.json()["code"]],
                    "changed": [changed.status_code, changed.json()["code"]],
                },
            }
        output_path.write_text(json.dumps(output, sort_keys=True), encoding="utf-8")
        return

    with client:
        before = _snapshot(db) if phase == "reader" else None
        response = launch(_KEY, raw_body=legacy_request_bytes)
        assert response.status_code == 200, response.text
        legacy = launch(_LEGACY_KEY, raw_body=legacy_request_bytes, legacy_header=True)
        assert legacy.status_code == 200, legacy.text
        if phase == "producer":
            assert response.headers.get("X-Idempotent-Replay") is None
            service = client.app.state._control_service
            dependency = service._control_store
            sql = getattr(dependency, "_target", dependency)
            complete = sql.complete_runtime_operation_intent_with_observation

            def lose_admission(**kwargs: Any):
                complete(**kwargs)
                raise RuntimeError("fixture interruption before commit")

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(
                    sql, "complete_runtime_operation_intent_with_observation", lose_admission
                )
                unresolved = launch(_PENDING_KEY)
            assert unresolved.status_code >= 500, unresolved.text
            enqueue = service._enqueue_job

            def commit_then_exit(**kwargs: Any) -> None:
                # The durable claim is visible while job admission waits for the other request.
                (root / "owner-pending").touch()
                _wait_for_marker(root / "contender-joined")
                enqueue(**kwargs)
                os._exit(_COMMITTED_WITHOUT_REPLY)

            output_path.write_text(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "response": response.json(),
                        "legacy": legacy.json(),
                        "owner": _snapshot(db),
                    }
                ),
                encoding="utf-8",
            )
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(service, "_enqueue_job", commit_then_exit)
                withheld = launch(_LATE_KEY)
            raise AssertionError(f"Owner returned before the forced exit: {withheld.text}")
        else:
            assert response.headers.get("X-Idempotent-Replay") == "true"
            assert legacy.headers.get("X-Idempotent-Replay") == "true"

            before_legacy_replay_checks = _snapshot(db)
            changed_legacy = launch(
                _LEGACY_KEY, raw_body=changed_recipient_bytes, legacy_header=True
            )
            assert changed_legacy.status_code == 409, changed_legacy.text
            assert changed_legacy.json()["code"] == "idempotency_key_reused", changed_legacy.text

            changed_typed = launch(_KEY, raw_body=changed_recipient_bytes)
            assert changed_typed.status_code == 409, changed_typed.text
            assert changed_typed.json()["code"] == "workflow_launch_intent_body_conflict", (
                changed_typed.text
            )

            explicitly_empty = deepcopy(body)
            explicitly_empty["data_source"]["data_view_request_ref"] = None
            empty_selector = launch(_LEGACY_KEY, explicitly_empty)
            assert empty_selector.status_code == 422, empty_selector.text

            viewer_bearer = _fixture_bearer("workflow-durable-intent-viewer")
            provider.put_claim(
                viewer_bearer,
                _claims(
                    tenant_id=_TENANT,
                    cell_id=cell.cell_id,
                    jti="jwt-workflow-viewer-replay",
                    roles=frozenset({PolicyOSRole.VIEWER}),
                ),
            )
            unauthorized_replay = client.post(
                _PATH,
                content=legacy_request_bytes,
                headers={
                    "Authorization": f"Bearer {viewer_bearer}",
                    "X-Tenant-ID": _TENANT,
                    "X-Idempotency-Key": _LEGACY_KEY,
                    "Content-Type": "application/json",
                },
            )
            assert unauthorized_replay.status_code == 403, unauthorized_replay.text

            legacy_exact_replay = launch(
                _LEGACY_KEY, raw_body=legacy_request_bytes, legacy_header=True
            )
            assert legacy_exact_replay.status_code == 200, legacy_exact_replay.text
            assert legacy_exact_replay.headers.get("X-Idempotent-Replay") == "true"
            assert legacy_exact_replay.json() == legacy.json()
            assert _snapshot(db) == before_legacy_replay_checks

            recovered = launch(_LATE_KEY)
            assert recovered.status_code == 200, recovered.text
            assert recovered.headers.get("X-Idempotent-Replay") == "true"
            original_late_response = json.loads(reply_path.read_text(encoding="utf-8"))
            assert recovered.json() == original_late_response
            assert recovered.json()["job_id"] == original_late_response["job_id"]
            pending = launch(_PENDING_KEY)
            assert pending.status_code == 409, pending.text
            assert pending.json()["code"] == "workflow_launch_intent_unresolved"
            dual = client.post(
                _PATH,
                json=body,
                headers={
                    **scope_headers,
                    "Idempotency-Key": _KEY,
                    "X-Idempotency-Key": _LEGACY_KEY,
                },
            )
            assert dual.status_code == 422, dual.text

            before_recipient_replay = _snapshot(db)
            recipient_replay = launch(_LATE_KEY, changed_recipient_body)
            assert recipient_replay.status_code == 409, recipient_replay.text
            assert recipient_replay.json()["code"] == "workflow_launch_intent_body_conflict"
            after_recipient_replay = _snapshot(db)
            assert before == before_recipient_replay == after_recipient_replay

            before_new_recipient = _snapshot(db)
            recipient_b_response = launch(_RECIPIENT_B_KEY, changed_recipient_body)
            assert recipient_b_response.status_code == 200, recipient_b_response.text
            assert recipient_b_response.headers.get("X-Idempotent-Replay") is None
            after_new_recipient = _snapshot(db)
            new_job_id = recipient_b_response.json()["job_id"]
            assert new_job_id not in {row[0] for row in before_new_recipient["jobs"]}
            assert len(after_new_recipient["jobs"]) == len(before_new_recipient["jobs"]) + 1
            assert len(after_new_recipient["creation"]) == (
                len(before_new_recipient["creation"]) + 1
            )
            assert len(after_new_recipient["outbox"]) == (len(before_new_recipient["outbox"]) + 1)
            assert len(after_new_recipient["intent"]) == (len(before_new_recipient["intent"]) + 1)

            service = client.app.state._control_service

            def queued_payload(job_id: str) -> dict[str, Any]:
                job = service._control_store.get_job(job_id)
                assert job is not None and job.payload_ref is not None
                with tenant_scope(None, tenant_id=_TENANT, cell_id=cell.cell_id):
                    return service._load_payload_ref(
                        job.payload_ref, kind="runtime.control_job_payload.workflow_run"
                    )

            original_payload = queued_payload(recovered.json()["job_id"])
            legacy_payload = queued_payload(legacy_exact_replay.json()["job_id"])
            recipient_b_payload = queued_payload(new_job_id)
            assert "data_view_request_ref" not in legacy_payload["state_payload"]["inputs"]
            assert "data_view_request_intent" not in legacy_payload
            assert original_payload["run_id"] == recovered.json()["run_id"]
            assert original_payload["state_payload"]["params"]["recipient"] == _RECIPIENT_A
            assert recipient_b_payload["run_id"] == recipient_b_response.json()["run_id"]
            assert recipient_b_payload["state_payload"]["params"]["recipient"] == _RECIPIENT_B
        output = {
            "pid": os.getpid(),
            "before": before,
            "response": response.json(),
            "legacy": legacy.json(),
            "recipient_replay": {
                "status_code": recipient_replay.status_code,
                "code": recipient_replay.json()["code"],
            },
            "replayed": recovered.json(),
            "after_replays": after_recipient_replay,
            "original_recipient": original_payload["state_payload"]["params"]["recipient"],
            "new_recipient": recipient_b_payload["state_payload"]["params"]["recipient"],
            "recipient_b_response": recipient_b_response.json(),
            "owner": _snapshot(db),
        }

    output_path.write_text(json.dumps(output, sort_keys=True), encoding="utf-8")


def test_ordinary_workflow_intent_reopens_in_a_second_runtime_process(tmp_path: Path) -> None:
    """A late owner commits once and exits before a fresh Runtime replays its receipt."""
    with _runtime_process(tmp_path, "producer") as producer:
        _wait_for_marker(tmp_path / "owner-pending", process=producer)
        with _runtime_process(tmp_path, "contender") as contender:
            _assert_worker_exit(contender, tmp_path, "contender")
        assert producer.poll() is None
        overlapping = json.loads((tmp_path / "contender.json").read_text(encoding="utf-8"))
        assert overlapping["before"] == overlapping["owner"]
        pending = overlapping["owner"]
        assert sorted(row[1] for row in pending["intent"]) == ["completed", "pending", "pending"]
        assert len(pending["jobs"]) == len(pending["creation"]) == len(pending["outbox"]) == 2
        (tmp_path / "contender-joined").touch()
        _assert_worker_exit(producer, tmp_path, "producer", exit_code=_COMMITTED_WITHOUT_REPLY)

    with closing(sqlite3.connect(tmp_path / "control.sqlite3")) as connection:
        stored = connection.execute(
            "SELECT result_ref_json FROM runtime_operation_intents "
            "WHERE intent_id = ? AND purpose = 'control.workflow_launch.v1' AND state = 'completed'",
            (hashlib.sha256(_LATE_KEY.encode()).hexdigest(),),
        ).fetchone()
    assert stored is not None
    (tmp_path / "committed-before-reply.json").write_text(stored[0], encoding="utf-8")

    with _runtime_process(tmp_path, "reader") as reader:
        _assert_worker_exit(reader, tmp_path, "reader")

    first = json.loads((tmp_path / "producer.json").read_text(encoding="utf-8"))
    fresh = json.loads((tmp_path / "reader.json").read_text(encoding="utf-8"))
    assert len({first["pid"], overlapping["pid"], fresh["pid"]}) == 3
    assert first["response"] == fresh["response"]
    assert first["legacy"] == fresh["legacy"]
    assert fresh["before"] == fresh["after_replays"]
    assert fresh["recipient_replay"] == {
        "status_code": 409,
        "code": "workflow_launch_intent_body_conflict",
    }
    assert fresh["original_recipient"] == _RECIPIENT_A
    assert fresh["new_recipient"] == _RECIPIENT_B
    owner = fresh["owner"]
    withheld = json.loads(stored[0])
    assert fresh["replayed"] == withheld
    expected = (
        fresh["response"],
        withheld,
        fresh["legacy"],
        fresh["recipient_b_response"],
    )
    assert owner["jobs"] == sorted([[item["job_id"], item["run_id"], 0] for item in expected])
    job_ids = sorted(item["job_id"] for item in expected)
    assert sorted(row[1] for row in owner["creation"]) == job_ids
    assert sorted(row[1] for row in owner["outbox"]) == job_ids
    assert sorted(row[1] for row in owner["intent"]) == [
        "completed",
        "completed",
        "completed",
        "pending",
    ]
    diagnostics = owner["diagnostics"]
    assert {job_id for job_id, _, _ in diagnostics} == set(job_ids)
    assert len({event_id for _, _, event_id in diagnostics}) == len(diagnostics)
    diagnostic_kinds = {
        tuple(kind for job_id, kind, _ in diagnostics if job_id == selected) for selected in job_ids
    }
    assert len(diagnostic_kinds) == 1
    (per_launch,) = diagnostic_kinds
    assert len(per_launch) == 3
    initial_rows = first["owner"]["row_digests"]
    for table, prior in pending["row_digests"].items():
        final = owner["row_digests"][table]
        unchanged = fresh["after_replays"]["row_digests"][table]
        assert set(unchanged) < set(final)
        increment = len(per_launch) if table == "diagnostics" else 1
        assert len(final) == len(unchanged) + increment, table
        if table == "intents":
            assert set(initial_rows[table]) < set(prior)
            assert set(initial_rows[table]) < set(unchanged)
            assert set(initial_rows[table]) < set(final)
        else:
            assert prior == initial_rows[table]
            assert len(unchanged) == len(prior) + increment, table
            assert set(prior) < set(unchanged)
            assert len(final) == len(prior) + 2 * increment, table
            assert set(prior) < set(final)


if __name__ == "__main__":
    _exercise_worker(Path(sys.argv[1]), sys.argv[2])
