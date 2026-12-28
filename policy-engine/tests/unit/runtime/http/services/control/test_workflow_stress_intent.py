"""Exercise scoped Runtime stress admission with its actual job and creation outbox."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import DataSnapshot, WorkflowRunRequest
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.security import tenant_scope
from polisyos.ir.governance.policy_spec import InterventionSpec, PolicySpec
from polisyos.ir.governance.policy_spec import ParameterSpec as PolicyParameterSpec
from polisyos.ir.governance.problem_frame import ObjectiveSpec, ProblemDomain, ProblemFrame
from polisyos.ir.kernel.values import RateValue
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.model_layer.types import OptimizationDirection as IROptimizationDirection
from polisyos.ir.model_layer.types import SelectorOperator
from polisyos.ir.trinity import TrinityBundle, persist_trinity_bundle_artifact
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.execution_policy import RuntimePrincipal
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.control.workflow_stress_intent import (
    _STRESS_INTENT_SELECTED_PAYLOAD_REF_KEY,
)
from polisyos.scientist.methods.doe import (
    AdversarialPlan,
    AdversarialStrategy,
    ParameterSpec,
    persist_adversarial_plan,
)
from polisyos.scientist.methods.search.objective import (
    OptimizationDirection,
    RawMetricObjective,
    configured_objective_rule_spec,
)
from polisyos.scientist.policy_design import PolicyCandidateSchema, persist_policy_candidate_schema
from tests._helpers import runtime_http
from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
from tests.unit.runtime.http.test_runtime_api_authz import (
    _build_secure_client,
    _CaptureOPA,
    _claims,
    _fixture_bearer,
)


def _selected_launch_body(cas_root: Path, tenant_id: str, cell_id: str) -> dict[str, Any]:
    """Write profiled source, candidate and finite plan through their normal stores."""
    store = FileSystemCAS(cas_root).for_tenant(tenant_id, cell_id)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        data = store.put_json(
            {"government_balance": 100},
            PutOptions(kind="tests.workflow_stress.observation", media_type="application/json"),
        )
        snapshot = store.put_json(
            DataSnapshot(data_ref=data),
            PutOptions(
                kind=DataSnapshot.ARTIFACT_KIND,
                media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                    version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
                ),
            ),
            return_selected_profile=True,
        )
        rate = RateValue(value=Decimal("0.1"))
        trinity = TrinityBundle(
            problem_frame=ProblemFrame(
                problem_id="stress_admission",
                domain=ProblemDomain.FISCAL,
                objectives=[
                    ObjectiveSpec(
                        objective_id="treasury_stock",
                        metric_id="government_balance",
                        direction=IROptimizationDirection.MAXIMIZE,
                    )
                ],
            ),
            policy_spec=PolicySpec(
                policy_id="stress_admission_policy",
                interventions=[
                    InterventionSpec(
                        intervention_id="tax_change",
                        kind="tax_policy",
                        target={
                            "kind": "predicate",
                            "field": "id",
                            "operator": SelectorOperator.EQUALS,
                            "value": "all",
                        },
                        schedule={"start_step": 0, "duration_steps": 1},
                        params={"rate": rate.as_ratio()},
                    )
                ],
                parameters=[
                    PolicyParameterSpec(
                        param_id="tax_rate",
                        intervention_id="tax_change",
                        param_path="rate",
                        default_value=rate,
                        min_value=RateValue(value=Decimal("0.05")),
                        max_value=RateValue(value=Decimal("0.2")),
                    )
                ],
            ),
            model_spec=ModelSpec(
                model_id="stress_admission_model", data_snapshot_ref=str(snapshot.artifact_id)
            ),
        )
        registry = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
        candidate = persist_policy_candidate_schema(
            store,
            PolicyCandidateSchema.from_trinity_bundle(trinity).model_copy(
                update={"parameter_schedule": []}
            ),
            inputs=[
                input_ref_from_artifact_ref(snapshot, role="world_model_data_snapshot"),
                input_ref_from_artifact_ref(registry, role="world_model_registry"),
            ],
            return_selected_profile=True,
        )
        trinity_ref = persist_trinity_bundle_artifact(
            ensure_ir_artifact_store(store),
            trinity,
            inputs=[input_ref_from_artifact_ref(candidate, role="policy_candidate")],
        )
        plan = persist_adversarial_plan(
            store,
            AdversarialPlan(
                parameter_specs=[
                    ParameterSpec(name="tax_rate", lower_bound=0.05, upper_bound=0.2, unit="ratio")
                ],
                strategy=AdversarialStrategy.GRID_EXTREME,
                max_iterations=2,
                vulnerability_threshold=100.0,
                stop_on_first_vulnerability=False,
            ),
        )
    rule = configured_objective_rule_spec(
        RawMetricObjective(
            "government_balance", direction=OptimizationDirection.MAXIMIZE, expected_unit="usd"
        )
    )
    return {
        "data_source": {"data_snapshot_ref": snapshot.model_dump(mode="json")},
        "registry_bundle_ref": registry.model_dump(mode="json"),
        "trinity_bundle_ref": trinity_ref.model_dump(mode="json"),
        "params": {"control_plane_transition": "legacy_shadow", "policy_mode": True},
        "stress_objective_intent": {
            "candidate_ref": candidate.model_dump(mode="json"),
            "plan_ref": plan.model_dump(mode="json"),
            "metric_id": "government_balance",
            "unit": "usd",
            "rule_spec": rule,
            "direction": "maximize",
            "threshold": 100.0,
        },
    }


def _same_bytes_other_views(
    body: dict[str, Any], cas_root: Path, tenant_id: str, cell_id: str
) -> tuple[dict[str, Any], ...]:
    """Author owned alternate views that preserve content and change lineage."""
    store = FileSystemCAS(cas_root).for_tenant(tenant_id, cell_id)
    snapshot = ArtifactRef.model_validate(body["data_source"]["data_snapshot_ref"])
    registry = ArtifactRef.model_validate(body["registry_bundle_ref"])
    candidate = ArtifactRef.model_validate(body["stress_objective_intent"]["candidate_ref"])

    def alternative(ref: ArtifactRef, extra_source: ArtifactRef) -> dict[str, Any]:
        manifest = store.get_manifest(ref)
        alternate = store.put_json(
            load_core_json_artifact(store, ref),
            PutOptions(
                kind=manifest.kind,
                media_type=manifest.media_type,
                schema=manifest.artifact_schema,
                inputs=[
                    *manifest.inputs,
                    input_ref_from_artifact_ref(extra_source, role="alternate_source"),
                ],
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        assert alternate.artifact_id == ref.artifact_id
        assert alternate.manifest_profile_sha256 != ref.manifest_profile_sha256
        return alternate.model_dump(mode="json")

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        return (
            {**body, "data_source": {"data_snapshot_ref": alternative(snapshot, registry)}},
            {**body, "registry_bundle_ref": alternative(registry, snapshot)},
            {
                **body,
                "stress_objective_intent": {
                    **body["stress_objective_intent"],
                    "candidate_ref": alternative(candidate, snapshot),
                },
            },
        )


def test_runtime_stress_intent_is_bound_before_dispatch_and_reopened_from_durable_creation(
    tmp_path: Path, pytestconfig: pytest.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prove authorization, exact plan and re-opening before exercising numerical scenarios."""
    env = runtime_http.build_runtime_api_env_with_fixture_catalog(
        tmp_path,
        include_test_client=False,
        app_kwargs={"repo_root": Path(pytestconfig.rootpath).resolve(strict=True)},
        monkeypatch=monkeypatch,
    )
    try:
        _exercise_runtime_stress_intent(env, Path(pytestconfig.rootpath), monkeypatch)
    finally:
        runtime_http.close_runtime_api_env(env)


def _exercise_runtime_stress_intent(
    env: dict[str, Any], repo_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id, foreign_id = env["tenant_a"], env["tenant_b"]
    opa = _CaptureOPA()
    client, cell, identities = _build_secure_client(
        env,
        opa_client=opa,
        claims_by_token={},
        repo_root=repo_root,
        catalog_source_selection=(
            env["app"].state.runtime_container.config.catalog_source_selection
        ),
    )
    headers_by_tenant = {}
    for subject_tenant, name in ((tenant_id, "owner"), (foreign_id, "foreign")):
        token = _fixture_bearer(f"workflow-stress-{name}")
        identities.put_claim(
            token,
            _claims(tenant_id=subject_tenant, cell_id=cell.cell_id, jti=f"jwt-stress-{name}"),
        )
        headers_by_tenant[subject_tenant] = {
            "Authorization": f"Bearer {token}",
            "X-Tenant-ID": subject_tenant,
        }
    body = _selected_launch_body(env["cas_root"], tenant_id, cell.cell_id)
    headers = headers_by_tenant[tenant_id]

    def launch_headers(base: dict[str, str], key: str) -> dict[str, str]:
        return {**base, "Idempotency-Key": f"workflow-stress-{key}"}

    path = "/api/v1/control/runs"
    with client:
        service = client.app.state.runtime_container.control_service
        fixture_service = env["app"].state.runtime_container.control_service
        assert fixture_service is not None
        assert (
            fixture_service._control_store.sqlite_lease_renewal_path()
            == service._control_store.sqlite_lease_renewal_path()
        )
        # The secured client and fixture app have separate embedded workers but
        # share this test's CAS-rooted control database. Stop both so the
        # explicit dispatch below remains the only worker for the admitted job.
        stop_embedded_control_worker(fixture_service)
        stop_embedded_control_worker(service)
        with pytest.raises(RuntimeHTTPError) as direct:
            service.launch_workflow_run(
                WorkflowRunRequest.model_validate(body),
                principal=RuntimePrincipal(
                    subject="user-1",
                    tenant_id=tenant_id,
                    cell_id=cell.cell_id,
                    roles=frozenset({"analyst"}),
                    authenticated=True,
                ),
            )
        assert direct.value.code == "workflow_stress_authorization_not_established"
        unauthenticated = client.post(
            path, headers=launch_headers({}, "unauthenticated"), json=body
        )
        assert unauthenticated.status_code == 401
        foreign = client.post(
            path,
            headers=launch_headers(headers_by_tenant[foreign_id], "foreign"),
            json=body,
        )
        assert foreign.status_code == 422, foreign.text
        missing_intent = client.post(path, headers=headers, json=body)
        assert missing_intent.status_code == 422, missing_intent.text
        assert missing_intent.json()["code"] == "operation_intent_key_required"
        changed = {
            **body,
            "stress_objective_intent": {**body["stress_objective_intent"], "threshold": 101.0},
        }
        rejected = client.post(
            path, headers=launch_headers(headers, "changed-intent"), json=changed
        )
        assert rejected.status_code == 422, rejected.text
        for index, alternate in enumerate(
            _same_bytes_other_views(body, env["cas_root"], tenant_id, cell.cell_id)
        ):
            rejected = client.post(
                path, headers=launch_headers(headers, f"alternate-{index}"), json=alternate
            )
            assert rejected.status_code == 422, rejected.text
            assert rejected.json()["code"] == "workflow_stress_selection_not_established"
        assert service._control_store.lease_next_job(worker_id="probe-no-admissions") is None

        accepted_headers = launch_headers(headers, "accepted")
        launch = client.post(path, headers=accepted_headers, json=body)
        assert launch.status_code == 200, launch.text
        job_id, run_id = launch.json()["job_id"], launch.json()["run_id"]
        replay = client.post(path, headers=accepted_headers, json=body)
        assert replay.status_code == 200, replay.text
        assert replay.headers["X-Idempotent-Replay"] == "true"
        assert replay.json() == launch.json()
        created = service._control_store.get_job_created_outbox_event(job_id)
        assert created is not None
        selected_payload = created.payload[_STRESS_INTENT_SELECTED_PAYLOAD_REF_KEY]
        assert selected_payload["artifact_id"] == created.payload["payload_ref"]
        assert any(
            getattr(check, "action_permission", None) is RuntimePermission.RUNS_LAUNCH
            for check in opa.inputs
        )
        observed = []

        def probe_scientist(state_payload, *, stress_intent_owner, **kwargs):
            with tenant_scope(None, tenant_id=foreign_id, cell_id=cell.cell_id):
                assert (
                    stress_intent_owner.resolve_stress_objective_intent(
                        run_id=run_id, tenant_id=foreign_id, cell_id=cell.cell_id
                    )
                    is None
                )
            admission = stress_intent_owner.resolve_stress_objective_intent(
                run_id=run_id, tenant_id=tenant_id, cell_id=cell.cell_id
            )
            assert admission is not None
            assert admission.created_event_id == created.event_id
            assert admission.created_at == created.created_at
            assert admission.actor_subject == "user-1"
            assert admission.intent_ref.model_dump(mode="json") == selected_payload
            assert admission.intent.model_dump(mode="json") == body["stress_objective_intent"]
            assert (
                state_payload["params"]["policy_candidate_ref"]
                == body["stress_objective_intent"]["candidate_ref"]
            )
            observed.append(admission)
            return {"run_id": run_id, "artifacts_index": {}}

        monkeypatch.setattr("polisyos.scientist.api.run_experiment", probe_scientist)
        dispatch_one_control_job(
            store=service._control_store,
            handler=service._process_control_job,
            expected_job_id=job_id,
        )
        terminal = service._control_store.get_job(job_id)
        assert terminal is not None
        assert terminal.state == "completed", terminal.error_message
        assert len(observed) == 1
        assert terminal.progress["authority_result"] == "candidate_only"

        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell.cell_id):
            assert (
                service.resolve_stress_objective_intent(
                    run_id=run_id, tenant_id=tenant_id, cell_id=cell.cell_id
                )
                == observed[0]
            )
        status = client.get(f"/api/v1/control/jobs/{job_id}", headers=headers)
        assert status.status_code == 200, status.text
        assert (
            status.json()["progress"]["workflow_stress_refutation"]["predicate_status"]
            == "not_established"
        )

        incomplete = dict(created.payload)
        del incomplete[_STRESS_INTENT_SELECTED_PAYLOAD_REF_KEY]
        database = service._control_store.sqlite_lease_renewal_path()
        assert database is not None
        with sqlite3.connect(database) as sql:
            sql.execute(
                "UPDATE control_outbox_events SET payload_json = ? WHERE event_id = ?",
                (json.dumps(incomplete), created.event_id),
            )
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell.cell_id):
            assert (
                service.resolve_stress_objective_intent(
                    run_id=run_id, tenant_id=tenant_id, cell_id=cell.cell_id
                )
                is None
            )
