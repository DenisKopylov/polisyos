"""Worker selection for candidate acquisition operations."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from polisyos.runtime.http.services.acquisition_action_service import (
    AcquisitionActionService,
    AcquisitionRouteMutationRequest,
    AcquisitionRouteReplayPins,
)
from polisyos.runtime.http.services.acquisition_surface_execution import (
    WorldBankWDIAcquisitionExecutionPort,
)
from polisyos.runtime.http.services.control_plane_store import ControlJobExecutionScope
from polisyos.runtime.quality.acquisition_timing import CANDIDATE_ACQUISITION_TIME_LIMITS_KEY
from polisyos.runtime.quality.acquisition_world_growth import (
    AcquisitionCandidateSourceRoute,
    AcquisitionWorldGrowthBridge,
    AcquisitionWorldGrowthConfig,
)


@pytest.mark.parametrize("variant", ["legacy_timed", "legacy_foreign_cell", "creation_pinned"])
def test_costed_candidate_worker_checks_exact_configured_route(
    variant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old pending jobs need an exact route and new jobs retain their creation limits."""
    route = AcquisitionCandidateSourceRoute.model_construct(
        tenant_id="tenant", cell_id="cell", run_id="run", route_id="source-route"
    )
    bridge = object.__new__(AcquisitionWorldGrowthBridge)
    bridge.config = AcquisitionWorldGrowthConfig(candidate_source_routes=(route,))
    port = object.__new__(WorldBankWDIAcquisitionExecutionPort)
    port._world_growth_bridge = bridge
    first_start = datetime.now(UTC)
    job = SimpleNamespace(
        job_id="costed-worker-job",
        run_id="run",
        kind="acquisition",
        attempt=2,
        created_at=first_start,
        started_at=first_start,
    )
    scope = ControlJobExecutionScope(
        status="established",
        tenant_id="tenant",
        cell_id="other-cell" if variant == "legacy_foreign_cell" else "cell",
        actor_subject="worker-test",
        actor_authenticated=True,
        actor_roles=(),
    )
    lease_reads = []

    class Store:
        def current_execution_job_admission(self) -> object:
            lease_reads.append(job.job_id)
            return SimpleNamespace(
                job=job, matches_job_record=lambda other: other is job, scope=scope
            )

    service = object.__new__(AcquisitionActionService)
    service.control_service = SimpleNamespace(_control_store=Store())
    service._authority_provider = None
    service._production_execution_port = port
    service._execution_port = port
    monkeypatch.setattr(service, "_execute_costed_acquisition_job", lambda *_: {"state": "done"})
    digest = "sha256:" + "5" * 64
    request = AcquisitionRouteMutationRequest(
        route_projection_hash=digest,
        planner_report_hash=digest,
        replay_pins=AcquisitionRouteReplayPins(
            source_job_id="origin",
            compiled_ref=digest,
            compiled_content_hash=digest,
            terminal_event_id="terminal",
            design_problem_ref=digest,
            cost_basis_hash=digest,
        ),
        idempotency_key="key",
    )
    payload = {
        "route_id": "source-route",
        "tenant_id": scope.tenant_id,
        "cell_id": scope.cell_id,
        "request": request.model_dump(mode="json"),
    }
    if variant == "creation_pinned":
        payload[CANDIDATE_ACQUISITION_TIME_LIMITS_KEY] = {
            "operation_timeout_seconds": 75,
            "reentry_timeout_seconds": 15,
        }

    result = service.handle_job(job, payload, scope)
    if variant == "legacy_foreign_cell":
        assert result == {"state": "done"}
        assert lease_reads == []
    else:
        assert result["state"] == "done"
        assert lease_reads == [job.job_id]
        timing = result["candidate_acquisition_timing"]
        assert timing["job_id"] == job.job_id
        assert timing["attempt"] == job.attempt
        assert timing["operation_timeout_seconds"] == (75 if variant == "creation_pinned" else 3600)
        assert timing["reentry_timeout_seconds"] == (15 if variant == "creation_pinned" else 1200)
