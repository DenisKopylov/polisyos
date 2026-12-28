"""Stress workflow launches have a durable owner before their dispatch."""

from __future__ import annotations

from pathlib import Path

import pytest

from polisyos.core.contracts.control import RunLaunchResponse, WorkflowRunRequest
from polisyos.core.contracts.runtime import ApiMeta
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.execution_policy import RuntimePrincipal
from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore


class _StressLaunchHarness:
    def __init__(self, store: ControlPlaneStore) -> None:
        self._control_store = store
        self.dispatches: list[str] = []

    def launch_workflow_run(
        self, request: WorkflowRunRequest, **_kwargs: object
    ) -> RunLaunchResponse:
        self.dispatches.append(str(request.stress_objective_intent))
        return RunLaunchResponse(
            meta=ApiMeta(request_id=f"request-{len(self.dispatches)}"),
            status="accepted",
            run_id=f"run-{len(self.dispatches)}",
            job_id=f"job-{len(self.dispatches)}",
            effective_execution_profile="dev",
            message="accepted",
        )


def _principal(issuer: str | None) -> RuntimePrincipal:
    return RuntimePrincipal(
        subject="same-subject",
        tenant_id="tenant-a",
        cell_id="cell-a",
        authenticated=True,
        actor_issuer_sha256=(f"sha256:{issuer}" if issuer is not None else None),
    )


def _launch(
    harness: _StressLaunchHarness,
    request: WorkflowRunRequest,
    principal: RuntimePrincipal,
    *,
    key: str = "stress-launch-intent-0001",
) -> tuple[RunLaunchResponse, bool]:
    return ControlPlaneService.launch_idempotent_stress_workflow_run(
        harness,  # type: ignore[arg-type]
        request,
        idempotency_key=key,
        request_id="request-live",
        principal=principal,
        actor_principal_type="user",
        authorization_proof=object(),
        authorization_request_body=b'{"stress_objective_intent":{}}',
        authorization_query_bytes=b"",
    )


def test_stress_launch_replays_once_and_isolates_verified_issuers(tmp_path: Path) -> None:
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite")
    harness = _StressLaunchHarness(store)
    request = WorkflowRunRequest.model_construct(stress_objective_intent={"candidate": "x"})

    first, replayed = _launch(harness, request, _principal("issuer-a"))
    duplicate, duplicate_replayed = _launch(harness, request, _principal("issuer-a"))
    isolated, isolated_replayed = _launch(harness, request, _principal("issuer-b"))

    assert not replayed and duplicate_replayed and not isolated_replayed
    assert first.run_id == duplicate.run_id
    assert isolated.run_id != first.run_id
    assert len(harness.dispatches) == 2


def test_stress_launch_requires_verified_user_issuer(tmp_path: Path) -> None:
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite")
    harness = _StressLaunchHarness(store)
    request = WorkflowRunRequest.model_construct(stress_objective_intent={"candidate": "x"})

    with pytest.raises(RuntimeHTTPError) as exc_info:
        _launch(harness, request, _principal(None))

    assert exc_info.value.code == "workflow_stress_intent_invalid"
    assert not harness.dispatches
