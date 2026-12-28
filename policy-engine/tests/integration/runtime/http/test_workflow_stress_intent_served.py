"""Qualify the served, independently selected finite stress objective."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing, contextmanager
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from polisyos.core.artifacts import (
    ArtifactRef,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.artifacts.manifest import ArtifactTenantContextInfo
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.control import (
    WorkflowDataSourceBinding,
    WorkflowRunRequest,
    WorkflowStressObjectiveIntent,
)
from polisyos.core.contracts.foundry import SimulationResult
from polisyos.core.security import tenant_scope
from polisyos.foundry.data_plane.bindings import load_input_bindings
from polisyos.foundry.execute.executor import load_state_snapshot
from polisyos.ir.governance.policy_spec import ParameterSpec as PolicyParameterSpec
from polisyos.ir.kernel.values import RateValue
from polisyos.ir.trinity import persist_trinity_bundle_artifact
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.deployment_security import (
    DeploymentSecurityConfig,
    build_deployment_security,
)
from polisyos.runtime.http.services.adapters.core_run import load_terminal_core_run_source
from polisyos.runtime.quality.substrate_registry import CatalogServingSourceSelection
from polisyos.scientist.methods.doe import (
    AdversarialPlan,
    AdversarialStrategy,
    ParameterSpec,
    persist_adversarial_plan,
)
from polisyos.scientist.methods.doe.stress_report import (
    StressTestReport,
    load_selected_stress_outcome_basis,
)
from polisyos.scientist.methods.search.objective import (
    OptimizationDirection,
    RawMetricObjective,
    configured_objective_rule_spec,
)
from polisyos.scientist.orchestration.engine import ExperimentState
from polisyos.scientist.orchestration.engine.executor import WorkflowReport
from polisyos.scientist.orchestration.engine.finalization import WorkflowStateFinalization
from polisyos.scientist.policy_design.schema import (
    load_policy_candidate_schema,
    persist_policy_candidate_schema,
)
from tests._helpers.acquisition_served_history import CELL, TENANT, _ExternalTrust
from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
from tests._helpers.program_graph_tax_subsidy_input import (
    INCOME_VALUES,
    prepare_program_graph_tax_subsidy_input_case,
)
from tests.unit.runtime.quality.test_catalog_source_identity import _selected_fixture

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_BALANCE = 10_000
_THRESHOLD = 9_950.0
_RATES = ("0.125", "0.25")
_OPERATOR = "acquisition-operator"
_PROJECTION = "workflow_stress_refutation"
_OTHER_TENANT = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


def _launch_request(store: FileSystemCAS, tmp_path: Path) -> WorkflowRunRequest:
    case = prepare_program_graph_tax_subsidy_input_case(
        tmp_path, opening_balance_usd=_BALANCE, store=store
    )
    original = load_policy_candidate_schema(store, case.policy_candidate_ref)
    policy = original.trinity_bundle.policy_spec
    minimum, maximum = (RateValue(value=Decimal(rate)) for rate in _RATES)
    policy = policy.model_copy(
        update={
            "parameters": [
                PolicyParameterSpec(
                    param_id="subsidy_rate",
                    intervention_id=policy.interventions[0].intervention_id,
                    param_path="rate",
                    default_value=minimum,
                    min_value=minimum,
                    max_value=maximum,
                )
            ]
        }
    )
    trinity = original.trinity_bundle.model_copy(update={"policy_spec": policy})
    candidate_ref = persist_policy_candidate_schema(
        store,
        original.model_copy(update={"trinity_bundle": trinity}),
        inputs=list(store.get_manifest(case.policy_candidate_ref).inputs),
        return_selected_profile=True,
    )
    trinity_ref = persist_trinity_bundle_artifact(
        ensure_ir_artifact_store(store),
        trinity,
        inputs=[input_ref_from_artifact_ref(candidate_ref, role="policy_candidate")],
    )
    plan = AdversarialPlan(
        strategy=AdversarialStrategy.GRID_EXTREME,
        max_iterations=2,
        stop_on_first_vulnerability=False,
        vulnerability_threshold=_THRESHOLD,
        parameter_specs=[
            ParameterSpec(
                name="subsidy_rate",
                lower_bound=float(minimum.as_ratio()),
                upper_bound=float(maximum.as_ratio()),
                unit="ratio",
            )
        ],
    )
    plan_ref = persist_adversarial_plan(
        store, plan, tenant_context=ArtifactTenantContextInfo(tenant_id=TENANT, cell_id=CELL)
    )
    rules = load_input_bindings(store, case.input_bindings_ref).rules
    return WorkflowRunRequest(
        data_source=WorkflowDataSourceBinding(data_snapshot_ref=case.data_snapshot_ref),
        registry_bundle_ref=case.registry_bundle_ref,
        trinity_bundle_ref=ArtifactRef.model_validate(trinity_ref.model_dump(mode="python")),
        stress_objective_intent=WorkflowStressObjectiveIntent(
            candidate_ref=candidate_ref,
            plan_ref=plan_ref,
            metric_id="government_balance",
            unit="usd",
            rule_spec=_raw_balance_rule(OptimizationDirection.MAXIMIZE),
            direction="maximize",
            threshold=_THRESHOLD,
        ),
        params={
            "control_plane_transition": "legacy_shadow",
            "policy_mode": True,
            "workflow_id": "scientist_policy_design",
            "foundry_input_binding_rules": [rule.model_dump(mode="json") for rule in rules],
        },
    )


def _raw_balance_rule(direction: OptimizationDirection) -> str:
    rule = configured_objective_rule_spec(
        RawMetricObjective("government_balance", direction=direction, expected_unit="usd")
    )
    assert rule is not None
    return rule


def _control_counts(db_path: Path) -> tuple[int, int, int]:
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as connection:
        jobs = connection.execute("SELECT COUNT(*) FROM control_jobs").fetchone()
        events = connection.execute("SELECT COUNT(*) FROM control_job_events").fetchone()
        outbox = connection.execute("SELECT COUNT(*) FROM control_outbox_events").fetchone()
    return jobs[0], events[0], outbox[0]


@contextmanager
def _rebind_fixture_job_creation_tenant(
    db_path: Path, *, job_id: str, tenant_id: str
) -> Iterator[None]:
    """Hold terminal data fixed while changing the job's paired fixture admission."""
    statements = (
        (
            "SELECT payload_json FROM control_job_events WHERE job_id = ? AND event_type = ?",
            "UPDATE control_job_events SET payload_json = ? WHERE job_id = ? AND event_type = ?",
            "job_created",
        ),
        (
            "SELECT payload_json FROM control_outbox_events WHERE job_id = ? AND topic = ?",
            "UPDATE control_outbox_events SET payload_json = ? WHERE job_id = ? AND topic = ?",
            "control.job.created",
        ),
    )
    with closing(sqlite3.connect(db_path)) as connection:
        originals = []
        with connection:
            for read, write, event_type in statements:
                [(raw,)] = connection.execute(read, (job_id, event_type)).fetchall()
                payload = json.loads(raw)
                assert payload["execution_scope"]["tenant_id"] == TENANT
                payload["execution_scope"]["tenant_id"] = tenant_id
                originals.append((write, raw, event_type))
                assert (
                    connection.execute(
                        write, (json.dumps(payload, sort_keys=True), job_id, event_type)
                    ).rowcount
                    == 1
                )
        try:
            yield
        finally:
            with connection:
                for write, raw, event_type in originals:
                    assert connection.execute(write, (raw, job_id, event_type)).rowcount == 1


def _source_balances(
    store: FileSystemCAS,
    report_ref: ArtifactRef,
    intent_ref: ArtifactRef,
    intent: WorkflowStressObjectiveIntent,
) -> tuple[dict[float, float], ArtifactRef]:
    report = validate_core_model_json_artifact(StressTestReport, store, report_ref)
    (component,) = report.score_components
    basis, _ = load_selected_stress_outcome_basis(store, component.outcome_basis_ref)
    assert basis.selected_intent_ref == intent_ref
    assert basis.candidate_ref == intent.candidate_ref
    assert basis.plan_ref == intent.plan_ref
    assert basis.complete and basis.expected_count == 2
    assert [row.status for row in basis.outcomes] == ["passed", "failed"]
    balances = {}
    metrics_refs = []
    for row in basis.outcomes:
        assert row.objective_evidence is not None and row.objective_evidence.execution is not None
        execution = row.objective_evidence.execution
        simulation = validate_core_model_json_artifact(
            SimulationResult, store, execution.simulation_result_ref
        )
        assert simulation.state_snapshot_ref is not None
        assert artifact_ref_identity_key(
            simulation.state_snapshot_ref
        ) == artifact_ref_identity_key(execution.snapshot_ref)
        final_state = load_state_snapshot(store, snapshot_ref=simulation.state_snapshot_ref)
        balances[row.parameter_values["subsidy_rate"]] = float(final_state.government_balance)
        metrics_refs.append(execution.metrics_ref)
    assert len({artifact_ref_identity_key(ref) for ref in metrics_refs}) == 2
    return balances, metrics_refs[0]


def _assert_finite_terminal_workflow(
    store: FileSystemCAS,
    runs_root: Path,
    run_id: str,
    job_id: str,
    report_ref: ArtifactRef,
    workflow_ref: ArtifactRef,
) -> None:
    terminal = load_terminal_core_run_source(store=store, core_runs_root=runs_root, run_id=run_id)
    assert terminal.manifest.control_job_id == job_id
    assert terminal.manifest.status == "ok"
    assert terminal.workflow_finalization_ref is not None
    receipt = validate_core_model_json_artifact(
        WorkflowStateFinalization, store, terminal.workflow_finalization_ref
    )
    state = validate_core_model_json_artifact(ExperimentState, store, receipt.final_state_ref)
    assert state.reports_index["workflow_report"] == workflow_ref
    assert workflow_ref.manifest_profile_sha256 is not None
    workflow = validate_core_model_json_artifact(WorkflowReport, store, workflow_ref)
    assert workflow.status == "ok"
    statuses = {node.alias: node.status for node in workflow.nodes}
    assert statuses["run_policy_blueprint_runtime"] == "ok"
    assert statuses.keys().isdisjoint(
        {
            "build_verified_policy_report",
            "run_policy_translation",
            "run_translator_compliance",
            "build_policy_output_bundle",
            "build_decision_packet",
        }
    )
    assert state.artifacts_index["stress_test_report_ref"] == report_ref
    level5 = state.params["policy_level5_gate"]
    assert level5["passed"] is False
    assert level5["score_status"] == "available"
    assert level5["robustness_score"] == 0.5
    assert state.params["policy_runtime_source_statuses"] == {
        "finite_stress": "available",
        "policy_evaluation": "not_established",
        "policy_promotion": "not_established",
    }


@pytest.mark.integration
def test_authorized_stress_selection_executes_and_replays_through_fresh_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Serve two physical rates under one admitted objective and reopen their evidence."""
    monkeypatch.delenv("POLISYOS_CELL_ID", raising=False)
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "research")
    monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "embedded")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    cas_root = tmp_path / "cas"
    runs_root = cas_root / "runs"
    code_root, owner_root, selected = _selected_fixture(tmp_path / "source-catalog")
    catalog_source = CatalogServingSourceSelection(
        snapshot_root=selected.snapshot_root,
        source_owner_root=owner_root,
        database_relative_path=selected.database_relative_path,
        catalog_run_profile="prod_full",
    )
    trust = _ExternalTrust(tmp_path)
    try:

        def new_app():
            return create_runtime_api_app(
                cas_root=cas_root,
                core_runs_root=runs_root,
                repo_root=code_root,
                catalog_source_selection=catalog_source,
                deployment_security=build_deployment_security(
                    DeploymentSecurityConfig.from_mapping(trust.raw)
                ),
                enable_security_middlewares=True,
            )

        def headers():
            return {
                "Authorization": trust.authorization_header(_OPERATOR),
                "X-Tenant-ID": TENANT,
                "Idempotency-Key": f"stress-intent-{uuid.uuid4().hex}",
            }

        with TestClient(new_app()) as launcher:
            service = launcher.app.state._control_service
            stop_embedded_control_worker(service)
            store = service._artifact_store.for_tenant(TENANT, CELL)
            with tenant_scope(None, tenant_id=TENANT, cell_id=CELL):
                request = _launch_request(store, tmp_path)
            intent = request.stress_objective_intent
            assert intent is not None
            body = request.model_dump(mode="json", exclude_none=True)
            db_path = service._control_store.sqlite_lease_renewal_path()
            assert db_path is not None
            assert _control_counts(db_path) == (0, 0, 0)

            rejected = launcher.post(
                "/api/v1/control/runs",
                json={
                    **body,
                    "stress_objective_intent": {
                        **body["stress_objective_intent"],
                        "rule_spec": _raw_balance_rule(OptimizationDirection.MINIMIZE),
                    },
                },
                headers=headers(),
            )
            assert rejected.status_code == 422, rejected.text
            assert rejected.json()["code"] == "workflow_stress_selection_not_established"
            assert _control_counts(db_path) == (0, 0, 0)

            accepted = launcher.post("/api/v1/control/runs", json=body, headers=headers())
            assert accepted.status_code == 200, accepted.text
            launch = accepted.json()
            job_id = launch["job_id"]
            run_id = launch["run_id"]
            pending = service._control_store.get_job(job_id)
            assert pending is not None and pending.state == "pending" and pending.started_at is None
            created = service._control_store.get_job_created_outbox_event(job_id)
            assert created is not None
            intent_ref = ArtifactRef.model_validate(
                created.payload["workflow_stress_payload_artifact_ref"]
            )

        # Recreate Runtime after the durable enqueue. The new service resumes
        # the saved job and runs it against the original selected inputs.
        with TestClient(new_app()) as resumed:
            service = resumed.app.state._control_service
            stop_embedded_control_worker(service)
            pending = service._control_store.get_job(job_id)
            assert pending is not None and pending.state == "pending"
            assert pending.started_at is None
            assert (
                dispatch_one_control_job(
                    store=service._control_store,
                    handler=service._process_control_job,
                    expected_job_id=job_id,
                )
                == job_id
            )
            completed = service._control_store.get_job(job_id)
            assert completed is not None and completed.state == "completed", completed
            assert completed.attempt == 1
            assert completed.started_at is not None and created.created_at <= completed.started_at
            counts_after_work = _control_counts(db_path)
            assert counts_after_work[0] == 1

        def fresh_projections():
            with TestClient(new_app()) as reader:
                reader_service = reader.app.state._control_service
                assert reader_service is not service
                stop_embedded_control_worker(reader_service)
                response = reader.get(f"/api/v1/control/jobs/{job_id}", headers=headers())
                assert response.status_code == 200, response.text
                assert response.json()["state"] == "completed"
                authority = reader.get(f"/api/v1/runs/{run_id}/authority-values", headers=headers())
                assert authority.status_code == 200, authority.text
                workflow_response = reader.get(f"/api/v1/runs/{run_id}/workflow", headers=headers())
                assert workflow_response.status_code == 200, workflow_response.text
                workflow = workflow_response.json()["workflow"]
                projection = response.json()["progress"][_PROJECTION]
                assert workflow["run_id"] == run_id
                assert workflow["summary"]["status"] == "ok"
                assert workflow["workflow_report_ref"]["kind"] == "scientist.workflow_report"
                assert workflow["nodes"]
                return projection, authority.json(), workflow

        projection, authority, workflow = fresh_projections()
        assert projection["predicate_status"] == "recomputed", projection
        assert projection["report_ref"]["kind"] == "scientist.stress_test_report"
        assert projection["score_status"] == "available"
        assert projection["score_profile"] == "finite_binary_scenario_v1"
        assert projection["total_scenarios_evaluated"] == 2
        assert projection["passed_count"] == 1
        assert projection["robustness_score"] == 0.5
        assert ArtifactRef.model_validate(projection["intent_ref"]) == intent_ref
        report_ref = ArtifactRef.model_validate(projection["report_ref"])
        assert authority["run_id"] == run_id
        assert len(authority["values"]) == 11
        ranking = next(
            value
            for value in authority["values"]
            if value["value_id"] == "scientific.stress_ranking"
        )
        assert ranking["state"] == "refused"
        assert ranking["refusal_code"] == "no_runtime_producer"
        assert "point" not in ranking
        selected = authority["stress_scenarios"]
        evidence = selected["scenario_evidence"]
        assert {key: value for key, value in selected.items() if key != "scenario_evidence"} == (
            projection
        )
        assert ArtifactRef.model_validate(evidence["plan_ref"]) == intent.plan_ref
        assert evidence["metric_id"] == intent.metric_id == "government_balance"
        assert evidence["unit"] == intent.unit == "usd"
        assert evidence["direction"] == intent.direction == "maximize"
        assert evidence["rule_spec"] == intent.rule_spec
        assert evidence["threshold"] == intent.threshold == _THRESHOLD
        assert evidence["strategy"] == "grid_extreme"
        assert evidence["max_iterations"] == 2
        assert evidence["stop_on_first_vulnerability"] is False
        assert evidence["parameter_specs"] == [
            {
                "name": "subsidy_rate",
                "unit": "ratio",
                "lower_bound": 0.125,
                "upper_bound": 0.25,
            }
        ]

        fresh_store = FileSystemCAS(cas_root).for_tenant(TENANT, CELL)
        with tenant_scope(None, tenant_id=TENANT, cell_id=CELL):
            _assert_finite_terminal_workflow(
                fresh_store,
                runs_root,
                run_id,
                job_id,
                report_ref,
                ArtifactRef.model_validate(workflow["workflow_report_ref"]),
            )
            balances, metrics_ref = _source_balances(fresh_store, report_ref, intent_ref, intent)
            report = validate_core_model_json_artifact(StressTestReport, fresh_store, report_ref)
            [component] = report.score_components
            assert ArtifactRef.model_validate(evidence["outcome_basis_ref"]) == (
                component.outcome_basis_ref
            )
            basis, _ = load_selected_stress_outcome_basis(fresh_store, component.outcome_basis_ref)
            assert [
                ArtifactRef.model_validate(case["source_ref"]) for case in evidence["cases"]
            ] == [outcome.objective_evidence.source_ref for outcome in basis.outcomes]
        expected = {
            float(rate): float(_BALANCE - sum(INCOME_VALUES) * Decimal(rate)) for rate in _RATES
        }
        assert balances == expected == {0.125: 9962.5, 0.25: 9925.0}
        assert sum(balance > _THRESHOLD for balance in balances.values()) == 1
        [passed_case, failed_case] = evidence["cases"]
        assert [case["occurrence_index"] for case in evidence["cases"]] == [0, 1]
        assert [case["parameter_values"] for case in evidence["cases"]] == [
            {"subsidy_rate": 0.125},
            {"subsidy_rate": 0.25},
        ]
        assert (passed_case["status"], passed_case["objective_value"]) == ("passed", 9962.5)
        assert passed_case["warning_code"] is passed_case["warning_reason"] is None
        assert (failed_case["status"], failed_case["objective_value"]) == ("failed", 9925.0)
        assert failed_case["warning_code"] == "objective_collapse"
        assert failed_case["warning_reason"] == report.vulnerabilities[0].description

        for ref in (metrics_ref, intent.plan_ref):
            assert ref.manifest_profile_sha256 is not None
            view = fresh_store._manifest_path_for_ref(ref.artifact_id, ref.manifest_profile_sha256)
            withheld = view.with_suffix(".withheld")
            view.rename(withheld)
            try:
                missing_evidence, unavailable, reopened_workflow = fresh_projections()
                assert missing_evidence["predicate_status"] == "not_established", missing_evidence
                assert missing_evidence.get("robustness_score") is None
                if ref == metrics_ref:
                    # The selected plan still resolves the report, but its score
                    # cannot be reconstructed without the measured outcomes.
                    assert ArtifactRef.model_validate(missing_evidence["report_ref"]) == report_ref
                    assert missing_evidence["intent_ref"] == projection["intent_ref"]
                else:
                    # Without the selected plan the intent cannot be admitted.
                    assert "report_ref" not in missing_evidence
                    assert "intent_ref" not in missing_evidence
                assert unavailable["values"] == authority["values"]
                assert "stress_scenarios" not in unavailable
                assert reopened_workflow == workflow
            finally:
                withheld.rename(view)
        assert fresh_projections() == (projection, authority, workflow)

        with (
            _rebind_fixture_job_creation_tenant(db_path, job_id=job_id, tenant_id=_OTHER_TENANT),
            TestClient(new_app()) as reader,
            monkeypatch.context() as patch,
        ):
            service = reader.app.state._control_service
            stop_embedded_control_worker(service)
            scope = service._control_store.historical_completed_job_execution_scope(
                job_id=job_id, expected_run_id=run_id
            )
            assert (scope.tenant_id, scope.cell_id) == (_OTHER_TENANT, CELL)
            index = reader.app.state.runtime_container.runtime_api_context.run_index
            indexed = index.get_run(run_id)
            assert indexed.details.tenant_id == TENANT
            assert indexed.details.control_job_id == job_id
            assert (
                sum(
                    artifact_ref_identity_key(ref) == artifact_ref_identity_key(report_ref)
                    for ref in indexed.details.root_artifacts
                )
                == 1
            )

            def unexpected_foreign_projection(*_args: object, **_kwargs: object) -> None:
                pytest.fail("The scoped reader reached the foreign terminal job projection")

            patch.setattr(
                service, "_current_workflow_stress_job_record", unexpected_foreign_projection
            )
            rejected = reader.get(f"/api/v1/control/jobs/{job_id}", headers=headers())
            assert rejected.status_code == 404
            assert rejected.json()["code"] == "not_found"
            sibling = reader.get(f"/api/v1/runs/{run_id}/authority-values", headers=headers())
            assert sibling.status_code == 200
            assert sibling.json() == {
                key: value for key, value in authority.items() if key != "stress_scenarios"
            }

        assert fresh_projections() == (projection, authority, workflow)
        with TestClient(new_app()) as foreign_reader:
            stop_embedded_control_worker(foreign_reader.app.state._control_service)
            denied = foreign_reader.get(
                f"/api/v1/runs/{run_id}/authority-values",
                headers={**headers(), "X-Tenant-ID": _OTHER_TENANT},
            )
            assert denied.status_code in {401, 403}, denied.text
            assert "stress_scenarios" not in denied.json()
        assert _control_counts(db_path) == counts_after_work
    finally:
        trust.close()
