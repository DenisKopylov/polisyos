"""Exercise the selected workflow launch intent through fresh secured Runtime apps."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

_KEY = "selected-workflow-origin"
_PENDING_KEY = "selected-workflow-unresolved"
_LATE_KEY = "selected-workflow-reply-withheld"
_LEGACY_KEY = "selected-workflow-legacy"
_PATH = "/api/v1/control/runs"
_TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
_OTHER_TENANT = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
_CELL = "018f47a0-0000-7000-8000-000000000001"


def _snapshot(sqlite_path: Path) -> dict[str, Any]:
    with sqlite3.connect(sqlite_path) as connection:
        return {
            "jobs": connection.execute(
                "SELECT job_id, run_id, attempt FROM control_jobs ORDER BY job_id"
            ).fetchall(),
            "creation": connection.execute(
                "SELECT event_id, job_id FROM control_job_events WHERE event_type = 'job_created'"
            ).fetchall(),
            "outbox": connection.execute(
                "SELECT event_id, job_id FROM control_outbox_events WHERE topic = 'control.job.created'"
            ).fetchall(),
            "intent": connection.execute(
                "SELECT run_id, state, event_id FROM runtime_operation_intents ORDER BY run_id"
            ).fetchall(),
        }


def _exercise_worker(root: Path, phase: str) -> None:
    import pytest

    from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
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
            json.dumps({"data_source": {"data_snapshot_ref": artifact_id}}), encoding="utf-8"
        )
    body = json.loads(body_path.read_text(encoding="utf-8"))
    reply_path = root / "committed-before-reply.json"

    def launch(key: str, request_body: dict[str, Any] | None = None):
        return client.post(
            _PATH,
            json=body if request_body is None else request_body,
            headers={**scope_headers, "Idempotency-Key": key},
        )

    with client:
        response = launch(_KEY)
        assert response.status_code == 200, response.text
        legacy = client.post(
            _PATH,
            json=body,
            headers={**scope_headers, "X-Idempotency-Key": _LEGACY_KEY},
        )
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

            def withhold_reply(**kwargs: Any) -> None:
                enqueue(**kwargs)
                raise RuntimeError("fixture interruption after commit")

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(service, "_enqueue_job", withhold_reply)
                withheld = launch(_LATE_KEY)
            assert withheld.status_code >= 500, withheld.text
            with sqlite3.connect(db) as connection:
                stored = connection.execute(
                    "SELECT result_ref_json FROM runtime_operation_intents "
                    "WHERE intent_id = ? AND state = 'completed'",
                    (hashlib.sha256(_LATE_KEY.encode()).hexdigest(),),
                ).fetchone()
            assert stored is not None
            reply_path.write_text(stored[0], encoding="utf-8")
        else:
            assert response.headers.get("X-Idempotent-Replay") == "true"
            assert legacy.headers.get("X-Idempotent-Replay") == "true"
            recovered = launch(_LATE_KEY)
            assert recovered.status_code == 200, recovered.text
            assert recovered.headers.get("X-Idempotent-Replay") == "true"
            assert recovered.json() == json.loads(reply_path.read_text(encoding="utf-8"))
            changed = launch(_KEY, {**body, "params": {"local_label": "changed intent"}})
            assert changed.status_code == 409, changed.text
            assert changed.json()["code"] == "workflow_launch_intent_body_conflict"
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
        output = {
            "pid": os.getpid(),
            "response": response.json(),
            "legacy": legacy.json(),
            "owner": _snapshot(db),
        }

    (root / f"{phase}.json").write_text(json.dumps(output, sort_keys=True), encoding="utf-8")


def test_ordinary_workflow_intent_reopens_in_a_second_runtime_process(tmp_path: Path) -> None:
    """A second independently initialized Runtime serves the exact original receipt."""
    repo_root = Path(__file__).resolve().parents[4]
    for phase in ("producer", "reader"):
        result = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), str(tmp_path), phase],
            cwd=repo_root,
            env={
                **os.environ,
                "PYTHONPATH": os.pathsep.join(
                    map(str, (repo_root / "src", repo_root, repo_root / "tests"))
                ),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
            timeout=150,
        )
        assert result.returncode == 0, result.stdout[-6000:]
    first = json.loads((tmp_path / "producer.json").read_text(encoding="utf-8"))
    second = json.loads((tmp_path / "reader.json").read_text(encoding="utf-8"))
    assert first["pid"] != second["pid"]
    assert first["response"] == second["response"]
    assert first["legacy"] == second["legacy"]
    assert first["owner"] == second["owner"]
    owner = second["owner"]
    withheld = json.loads((tmp_path / "committed-before-reply.json").read_text(encoding="utf-8"))
    expected = (second["response"], withheld, second["legacy"])
    assert owner["jobs"] == sorted([[item["job_id"], item["run_id"], 0] for item in expected])
    job_ids = sorted(item["job_id"] for item in expected)
    assert sorted(row[1] for row in owner["creation"]) == job_ids
    assert sorted(row[1] for row in owner["outbox"]) == job_ids
    assert sorted(row[1] for row in owner["intent"]) == ["completed", "completed", "pending"]


if __name__ == "__main__":
    _exercise_worker(Path(sys.argv[1]), sys.argv[2])
