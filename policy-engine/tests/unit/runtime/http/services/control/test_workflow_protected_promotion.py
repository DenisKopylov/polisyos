"""Prove stock Blueprint L6 uses the job owner and the actual N9 writer."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import ArtifactWriteOptions
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.control import WorkflowRunRequest
from polisyos.core.contracts.owned_attempt_anchor import SelectedArtifactRef
from polisyos.core.contracts.protected_promotion import (
    ProtectedPromotionResult,
    ProtectedPromotionScope,
)
from polisyos.core.security import tenant_scope
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.trinity import TrinityBundle
from polisyos.runtime.http.execution_policy import RuntimeExecutionPolicyResolver, RuntimePrincipal
from polisyos.runtime.http.services.control import ControlPlaneService
from polisyos.runtime.http.services.control.workflow_protected_promotion import (
    _WorkflowProtectedPromotion,
)
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from polisyos.scientist.api import run_experiment
from polisyos.scientist.nodes.builtins.decide import run_policy_blueprint_runtime as blueprint
from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    TargetPopulationSpec,
    persist_policy_candidate_schema,
)
from tests._helpers import runtime_http
from tests._helpers.control_worker import dispatch_one_control_job
from tests._helpers.protected_promotion import appoint_sandbox_n9
from tests._helpers.runtime_http import _build_registry_providers
from tests.unit.remediation.test_fun_03 import _install_actual_runtime_node_dependencies

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.contracts.protected_promotion import ProtectedPromotionRunPort

_PURPOSE = "sandbox_internal_policy_status_promotion"


def test_protected_promotion_admits_legacy_and_current_candidate_versions(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    owner = _WorkflowProtectedPromotion(
        control_store=None,
        artifact_store=store,
        runtime=None,
        admission=None,
        tenant_id="fixture-tenant",
        cell_id="fixture-cell",
        requester_identity="fixture-actor",
        attempt_id="fixture-job:1",
        purpose=_PURPOSE,
    )
    for version in ("1.0", "1.1"):
        candidate = PolicyCandidateSchema(
            schema_version=version,
            candidate_id=f"candidate_v{version.replace('.', '_')}",
            trinity_bundle=TrinityBundle(
                problem_frame=ProblemFrame(
                    problem_id=f"problem_v{version.replace('.', '_')}",
                    domain=ProblemDomain.SOCIAL,
                ),
                policy_spec=PolicySpec(policy_id=f"policy_v{version.replace('.', '_')}"),
                model_spec=ModelSpec(
                    model_id=f"model_v{version.replace('.', '_')}",
                    data_snapshot_ref="sha256:" + "1" * 64,
                ),
            ),
            target_population=TargetPopulationSpec(
                population_id="all", description="Compatibility fixture"
            ),
        )
        ref = persist_policy_candidate_schema(store, candidate, return_selected_profile=True)
        scope = owner._candidate_scope(SelectedArtifactRef.model_validate(ref.model_dump()))
        assert scope.subject_id == candidate.trinity_bundle.problem_frame.problem_id


def test_authenticated_workflow_l6_effect_and_cold_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config
) -> None:
    # Use the existing bounded Blueprint harness for non-promotion dependencies.
    # Its stock Blueprint node, Funnel, actual L4 and L6 still execute.
    harness = _install_actual_runtime_node_dependencies(monkeypatch, tmp_path, mode="normal")
    artifact_store = harness["store"].with_ambient_ownership_enforcement()
    candidate = harness["candidate"]
    principal = RuntimePrincipal(
        subject="selected-promotion-actor",
        tenant_id="fixture-tenant",
        cell_id="fixture-cell",
        roles=frozenset({"analyst"}),
        authenticated=True,
    )
    scope = ProtectedPromotionScope(
        tenant_id="fixture-tenant",
        cell_id="fixture-cell",
        subject_id=candidate.trinity_bundle.problem_frame.problem_id,
        purpose=_PURPOSE,
    )
    db_path = tmp_path / "control.sqlite3"
    database = ControlPlaneStore(backend="sqlite", sqlite_path=db_path)
    with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
        stored_candidate = persist_policy_candidate_schema(
            artifact_store, candidate, return_selected_profile=True
        )
        candidate_ref = SelectedArtifactRef.model_validate(stored_candidate.model_dump())
        authority = appoint_sandbox_n9(
            store=database,
            artifact_store=artifact_store,
            scope=scope,
            candidate_ref=candidate_ref,
            requester_identity=principal.subject,
        )
        owned_inputs = {
            purpose: artifact_store.put_json(
                {"fixture": purpose},
                ArtifactWriteOptions(kind=f"tests.fun_03.{purpose}", media_type="application/json"),
                return_selected_profile=True,
            )
            for purpose in ("selection", "calibration", "voi", "data")
        }
    bounded_request = replace(
        blueprint.resolve_policy_runtime_request(harness["ctx"], harness["state"]),
        candidate_ref=stored_candidate,
    )
    monkeypatch.setattr(blueprint, "resolve_policy_runtime_request", lambda *_: bounded_request)
    monkeypatch.setattr(
        blueprint, "persist_benchmark_evaluation", lambda *_a, **_kw: owned_inputs["selection"]
    )
    monkeypatch.setattr(
        blueprint, "_ensure_calibration_report", lambda *_a, **_kw: owned_inputs["calibration"]
    )
    monkeypatch.setattr(blueprint, "persist_voi_run_report", lambda *_a, **_kw: owned_inputs["voi"])
    resolver = RuntimeExecutionPolicyResolver(
        default_profile="dev",
        worker_backend="external",
        state_store_backend="sqlite",
        sqlite_path=str(db_path),
        postgres_dsn=None,
    )
    catalog_env = runtime_http.build_runtime_api_env_with_fixture_catalog(
        tmp_path / "catalog-fixture",
        include_test_client=False,
        app_kwargs={"repo_root": pytestconfig.rootpath.resolve(strict=True)},
        monkeypatch=monkeypatch,
    )
    try:
        catalog_container = catalog_env["app"].state.runtime_container
        catalog_source_selection = (
            catalog_container.control_registry_providers.catalog_source_selection
        )
        assert catalog_source_selection is not None
    finally:
        runtime_http.close_runtime_api_env(catalog_env)
    with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
        service = ControlPlaneService(
            cas_root=artifact_store.root,
            core_runs_root=artifact_store.root / "runs",
            artifact_store=artifact_store,
            control_store=database,
            protected_promotion_runtime=authority.port,
            protected_promotion_purpose=_PURPOSE,
            policy_resolver=resolver,
            registry_providers=replace(
                _build_registry_providers(),
                catalog_source_selection=catalog_source_selection,
            ),
        )
    receipts = []

    def prove_scientist_boundary(
        payload: dict[str, object],
        *,
        protected_promotion: ProtectedPromotionRunPort,
        **kwargs: object,
    ) -> dict[str, object]:
        assert "protected_promotion" not in payload
        assert not {"tenant_id", "cell_id"}.intersection(payload)
        request = protected_promotion.prepare(candidate_ref=candidate_ref)
        assert request is not None
        current = database.current_execution_job_admission()
        assert request.requester_identity == current.scope.actor_subject == principal.subject
        assert request.attempt_id == f"{current.job.job_id}:{current.attempt}"
        assert request.scope == scope
        assert request.selected_source_ref == authority.head.selected_source_ref
        assert request.expected_predecessor_ref is None
        assert authority.port.get_receipt(request) is None

        forged = request.model_copy(update={"requester_identity": "forged-caller"})
        rejected = protected_promotion(forged)
        assert rejected.status == "blocked"
        assert rejected.reason == "protected_promotion_workflow_binding_mismatch"

        upstream_ref = owned_inputs["data"].model_dump(mode="json")
        first = run_experiment(
            {**payload, "artifacts_index": {"unrelated_upstream_artifact": upstream_ref}},
            protected_promotion=protected_promotion,
            **kwargs,
        )
        assert first["artifacts_index"]["unrelated_upstream_artifact"] == upstream_ref
        params = first["params"]
        serialized = params["_funnel_outcome"]["stage_results"]["6"]
        result = ProtectedPromotionResult.model_validate_json(
            json.dumps(serialized["feedback"]["protected_promotion_result"])
        )
        assert result.status == "committed", result
        assert result.receipt is not None
        assert result.receipt.request == request
        assert result.receipt.status == "internally_promoted"
        receipts.append(result.receipt)

        replayed_request = protected_promotion.prepare(candidate_ref=candidate_ref)
        assert replayed_request == request
        replayed = protected_promotion(replayed_request)
        assert replayed.status == "replayed"
        assert replayed.receipt == result.receipt
        assert params["policy_promotion_projection_status"]["status"] == "reported_only"
        assert "policy_promotion_result" not in params
        assert harness["backend_calls"] == ["full"]
        assert harness["runner_calls"] == []
        assert harness["promotion_writes"] == []
        return first

    # Exercise the stock workflow builder and executor while bounding this test
    # to the ordinary Blueprint node and its built-in stage pipeline.
    bounded_blueprint = WorkflowSpec(
        workflow_id="scientist_policy_design",
        required_binds=["run_id", "inputs.registry_bundle_ref"],
        nodes=[
            NodeInvocation(
                alias="run_policy_blueprint_runtime",
                node_id="scientist.node_run_policy_blueprint_runtime@1.0.0",
            )
        ],
    )
    monkeypatch.setattr(
        "polisyos.scientist.orchestration.workflows.builder.policy_design_workflow_spec",
        lambda: bounded_blueprint,
    )
    monkeypatch.setattr("polisyos.scientist.api.run_experiment", prove_scientist_boundary)
    try:
        with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
            launch = service.launch_workflow_run(
                WorkflowRunRequest(
                    data_source={"data_snapshot_ref": str(owned_inputs["data"].artifact_id)},
                    params={
                        "control_plane_transition": "legacy_shadow",
                        "workflow_id": "scientist_policy_design",
                    },
                ),
                principal=principal,
            )
        dispatch_one_control_job(
            store=database,
            handler=service._process_control_job,
            expected_job_id=launch.job_id,
        )
        job = database.get_job(launch.job_id)
        assert job is not None
        assert job.state == "completed", job.error_message
        assert len(receipts) == 1
    finally:
        service.close()
        database.close()

    receipt = receipts[0]
    fresh = ControlPlaneStore(backend="sqlite", sqlite_path=db_path)
    try:
        assert fresh.get_protected_promotion_receipt(receipt.request) == receipt
        head = fresh.get_protected_promotion_head(scope)
        assert head is not None and head.current_effect_ref == receipt.receipt_ref
        with sqlite3.connect(db_path) as rows:
            assert rows.execute(
                "SELECT count(*) FROM runtime_protected_promotion_effects"
            ).fetchone() == (1,)
    finally:
        fresh.close()
