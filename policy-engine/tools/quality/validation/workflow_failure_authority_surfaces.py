"""Live readback and validation helpers for workflow failure authority surfaces."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

FIXTURE_TENANT_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
FIXTURE_CELL_ID = "cell-a"


def _await_terminal_response(service: Any, job_id: str) -> Any:
    response = service.get_job_status(job_id)
    attempts = 0
    while response.state in {"pending", "running"} and attempts < 20:
        if service._worker is None:
            raise RuntimeError("Durable proof worker was not initialized")
        service._worker.dispatch_once()
        response = service.get_job_status(job_id)
        attempts += 1
    if response.state not in {"completed", "failed"}:
        raise RuntimeError(f"Durable proof job did not reach terminal state: {response.state}")
    return response


def _surface_readbacks(
    *,
    cas_root: Path,
    progress: dict[str, Any],
    progress_artifact_id: str,
    scenario: str,
    terminal_job: dict[str, Any],
) -> list[dict[str, Any]]:
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.quality.authority import authority_surface_decision
    from polisyos.runtime.quality.public_export import (
        PublicExportRedactionError,
        build_public_export_bundle,
    )

    try:
        from fastapi.testclient import TestClient
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise RuntimeError(
            "Workflow failure authority validator requires fastapi testclient"
        ) from exc

    app = create_runtime_api_app(
        cas_root=cas_root,
        core_runs_root=cas_root / "runs",
        allow_unscoped_artifacts=True,
        allow_fixture_identity=True,
        enable_response_compression=False,
        enable_security_middlewares=False,
    )
    readbacks: list[dict[str, Any]] = [
        {
            "surface": "run",
            "read_method": "ControlPlaneService.get_job_status",
            "observed_job_state": terminal_job["state"],
            "observed_authority_result": progress.get("authority_result"),
            "decision": authority_surface_decision(progress, surface="run").model_dump(mode="json"),
        }
    ]
    with TestClient(app, raise_server_exceptions=False) as client:
        route_specs = (
            (
                "artifact",
                "GET",
                f"/api/v1/artifacts/{progress_artifact_id}/content",
                {"headers": {"Accept": "application/json"}},
            ),
            (
                "lineage",
                "GET",
                f"/api/v1/artifacts/{progress_artifact_id}/lineage",
                {},
            ),
            (
                "export",
                "GET",
                f"/api/v1/artifacts/{progress_artifact_id}/export",
                {},
            ),
            (
                "dashboard",
                "POST",
                f"/api/v1/artifacts/{progress_artifact_id}/render",
                {
                    "json": {
                        "genre": "postanova_kmu",
                        "jurisdiction": "ua",
                        "language": "uk",
                        "trust_view": True,
                    }
                },
            ),
        )
        for surface, method, path, kwargs in route_specs:
            response = (
                client.post(path, **kwargs) if method == "POST" else client.get(path, **kwargs)
            )
            body = response.json()
            extensions = body.get("extensions") if isinstance(body, dict) else None
            if (
                not isinstance(extensions, dict)
                or response.status_code != 409
                or body.get("code") != "authority_surface_admission_blocked"
                or extensions.get("artifact_ref_or_route") != path
                or not isinstance(extensions.get("authority_surface_decision"), dict)
            ):
                raise ValueError("workflow_http_authority_response_invalid")
            decision = _validated_surface_decision(extensions["authority_surface_decision"])
            if decision["surface"] != surface:
                raise ValueError("workflow_http_authority_surface_mismatch")
            readbacks.append(
                {
                    "surface": surface,
                    "read_method": f"{method} {path}",
                    "status_code": response.status_code,
                    "response_code": body["code"],
                    "response_artifact_ref_or_route": extensions["artifact_ref_or_route"],
                    "decision": decision,
                }
            )

    public_packet_readback: dict[str, Any]
    try:
        bundle = build_public_export_bundle(
            run_id=str(terminal_job["run_id"]),
            artifacts={"progress": progress},
            generated_at=datetime.now(UTC),
        )
    except PublicExportRedactionError as exc:
        if exc.code != "authority_surface_blocked":
            raise ValueError("workflow_public_authority_response_invalid") from exc
        decisions = _validated_public_decisions(exc.authority_surface_decisions)
        public_packet_readback = {
            "surface": "public_packet",
            "read_method": "build_public_export_bundle",
            "blocked_or_downgraded": True,
            "error_code": exc.code,
            "decisions": decisions,
        }
    else:
        decisions = _validated_public_decisions(
            bundle["semantic_audit"]["authority_surface_decisions"]
        )
        public_packet_readback = {
            "surface": "public_packet",
            "read_method": "build_public_export_bundle",
            "blocked_or_downgraded": True,
            "decisions": decisions,
        }
    readbacks.append(public_packet_readback)
    return readbacks


def _validated_surface_decision(value: Any) -> dict[str, Any]:
    from polisyos.runtime.quality.authority import AuthoritySurfaceDecision

    result = AuthoritySurfaceDecision.model_validate(value).model_dump(mode="json")
    if result != value:
        raise ValueError("workflow_surface_decision_raw_shape_invalid")
    return result


def _validated_public_decisions(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise ValueError("workflow_public_authority_response_invalid")
    public_count = 0
    for item in value:
        if not isinstance(item, dict) or item.get("artifact_key") != "progress":
            raise ValueError("workflow_public_authority_response_invalid")
        decision = _validated_surface_decision(item["decision"])
        if not decision["consumed_authority_boundary"] or not (
            decision["blocking"] or decision["visible_downgrade"]
        ):
            raise ValueError("workflow_public_authority_response_invalid")
        public_count += decision["surface"] == "public_packet"
    if public_count != 1:
        raise ValueError("workflow_public_authority_response_invalid")
    return copy.deepcopy(value)


def _clean_completion_probe(sqlite_path: Path) -> dict[str, Any]:
    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore

    store = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    try:
        store.create_job(
            job_id="job-clean-completion-probe",
            kind="workflow_run",
            run_id="run-clean-completion-probe",
            pipeline_id=None,
            requested_execution_profile=None,
            effective_execution_profile="dev",
            policy_flags={},
            capability_manifest_ref=None,
            payload_ref=None,
            submitted_by="validator",
        )
        store.complete_job(
            job_id="job-clean-completion-probe",
            progress={
                "state": "failed",
                "runtime_state": "blocked",
                "authority_path": "workflow_failure",
                "authority_result": "repair_required",
                "legacy_path_disposition": "blocked_workflow_failure_ring2_withheld",
                "failure": {
                    "code": "workflow_failed_non_authority",
                    "message": "clean completion probe failed",
                },
            },
        )
        record = store.get_job("job-clean-completion-probe")
        if record is None:
            raise RuntimeError("clean completion probe record missing")
        return {
            "attempted_state_after": "completed",
            "observed_job_state": record.state,
            "blocked_clean_completion": record.state == "failed",
            "error_message": record.error_message,
        }
    finally:
        store.close()


def _claim_route_fixture_owner(store: Any, *artifact_ids: Any) -> None:
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext

    # The render route resolves ownership from finalized run manifests as well
    # as CAS ownership. This run captures the readback artifacts; it does not
    # replace or relabel the workflow execution that produced their contents.
    capture = RunContext.start(
        store,
        registry_bundle=build_default_registry_bundle(store).bundle_ref,
        tenant_id=FIXTURE_TENANT_ID,
        cell_id=FIXTURE_CELL_ID,
    )
    for artifact_id in artifact_ids:
        manifest = store.get_manifest(artifact_id)
        capture.add_output(
            ArtifactRef(
                artifact_id=manifest.artifact_id,
                kind=manifest.kind,
                media_type=manifest.media_type,
            )
        )
    capture.finalize()


def _validate_readback(
    scenario: str,
    readback: dict[str, Any],
    issues: list[dict[str, str]],
) -> None:
    surface = str(readback.get("surface") or "")
    if surface == "clean_completion_probe":
        if readback.get("blocked_clean_completion") is not True:
            issues.append({"code": "clean_completion_probe_not_blocked"})
        return
    if surface == "public_packet":
        try:
            if "error_code" in readback and readback["error_code"] != "authority_surface_blocked":
                raise ValueError("workflow_public_authority_response_invalid")
            _validated_public_decisions(readback["decisions"])
        except (KeyError, TypeError, ValueError):
            issues.append(
                {"code": "workflow_public_authority_response_invalid", "scenario": scenario}
            )
        return
    if surface in {"artifact", "lineage", "export", "dashboard"} and (
        readback.get("response_code") != "authority_surface_admission_blocked"
        or not readback.get("response_artifact_ref_or_route")
    ):
        issues.append(
            {
                "code": "workflow_http_authority_response_invalid",
                "scenario": scenario,
                "surface": surface,
            }
        )
    decision = readback.get("decision")
    if not isinstance(decision, dict):
        issues.append(
            {
                "code": "workflow_failure_authority_decision_missing",
                "scenario": scenario,
                "surface": surface,
            }
        )
        return
    try:
        _validated_surface_decision(decision)
    except (TypeError, ValueError):
        issues.append(
            {"code": "workflow_surface_decision_invalid", "scenario": scenario, "surface": surface}
        )
        return
    if decision.get("consumed_authority_boundary") is not True:
        issues.append(
            {
                "code": "workflow_failure_authority_boundary_not_consumed",
                "scenario": scenario,
                "surface": surface,
            }
        )
    if not (decision.get("blocking") or decision.get("visible_downgrade")):
        issues.append(
            {
                "code": "workflow_failure_authority_surface_not_blocked_or_downgraded",
                "scenario": scenario,
                "surface": surface,
            }
        )
    if surface in {"artifact", "lineage", "export", "dashboard"} and (
        readback.get("status_code") != 409
    ):
        issues.append(
            {
                "code": "workflow_failure_authority_route_not_blocked",
                "scenario": scenario,
                "surface": surface,
                "status_code": str(readback.get("status_code")),
            }
        )


def _workflow_completion_strangle_receipt() -> dict[str, Any]:
    return {
        "predecessor_ref": (
            "runtime.http.services.control.run_lifecycle.workflow_run."
            "complete_job_unconditional_completed"
        ),
        "replacement_ref": (
            "runtime.http.services.control_plane_store.complete_job."
            "fail_closed_workflow_failure_progress"
        ),
        "disposition": "fenced_default_flipped",
        "default_before": (
            "workflow failure progress could be completed by a direct complete_job caller"
        ),
        "default_after": (
            "workflow failure progress is converted to failed before completion events"
        ),
        "guard_ref": (
            "tests/unit/runtime/http/test_control_plane_store.py::"
            "test_control_plane_store_rejects_clean_completion_for_failed_workflow_progress"
        ),
        "remaining_callers": [
            "runtime.http.services.control.run_lifecycle._process_control_job",
            "tests and diagnostics that intentionally call complete_job",
        ],
        "remaining_callers_disposition": ("all callers pass through store-level fail-closed guard"),
        "removed_loc": "src/polisyos/runtime/http/services/control_plane_store.py::complete_job",
        "verified_by": [
            "tools/quality/validation/check_layer3_workflow_failure_authority.py "
            "--check --repo-root .",
        ],
    }
