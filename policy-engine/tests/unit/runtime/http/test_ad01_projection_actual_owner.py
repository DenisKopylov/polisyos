"""Real Runtime-owner source-selection witness; full E02 replay remains separate."""

import contextvars
import json
import logging
import sys
import time
from contextlib import suppress
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from threading import Condition, Event, Lock, get_ident
from types import MethodType
from typing import Any, Self
from uuid import uuid4

import pytest
from _helpers.completed_ex_ante_runtime import (
    launch_completed_ex_ante_source,
    launch_completed_workflow,
    selected_ex_ante_request,
)
from _helpers.control_worker import stop_embedded_control_worker

from polisyos.core.artifacts import load_core_json_artifact, validate_core_model_json_artifact
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.runtime import (
    CompletedExAnteCandidateSource,
    MethodMetricCandidateScore,
)
from polisyos.core.run.context import RunContext
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.ir import UncertaintyType
from polisyos.runtime.http.execution_policy import RuntimePrincipal
from polisyos.runtime.http.security import build_fixture_identity_claims
from polisyos.scientist.methods.search.adapters import LegacySearchServiceAdapter
from polisyos.scientist.methods.search.contracts import EvaluationBundle
from polisyos.scientist.methods.search.controller import SearchConfig, SearchController
from polisyos.scientist.methods.search.frontier import policy_candidate_hash
from polisyos.scientist.methods.search.funnel.level3_medium import Level3MediumFidelity
from polisyos.scientist.methods.search.funnel.level4_full import Level4FullFidelity
from polisyos.scientist.methods.search.funnel.orchestrator import FunnelOrchestrator
from polisyos.scientist.methods.search.funnel.types import (
    FunnelExecutedWorkPacket,
    UncertaintyEnvelope,
    UncertaintyEstimate,
)
from polisyos.scientist.methods.search.objective import (
    CompositeObjective,
    ObjectiveScoreStatus,
    _ConfiguredSearchMetricObjective,
)
from polisyos.scientist.methods.search.pareto_registry import ParetoRegistry
from polisyos.scientist.methods.search.stopping import MaxIterations
from polisyos.scientist.methods.search.strategies.adapter import StrategyAdapter
from polisyos.scientist.methods.search.strategies.random import RandomSearchStrategy
from polisyos.scientist.methods.search.strategies.space import SearchSpace
from polisyos.scientist.methods.search.strategies.types import ParameterBounds, ParameterType
from polisyos.scientist.methods.search.voi_scheduler import (
    _policy_evaluation_vector_source_chain_matches_store,
)
from polisyos.scientist.nodes.builtins.decide import policy_runtime_support
from polisyos.scientist.nodes.builtins.decide.build_policy_output_bundle import (
    BuildPolicyOutputBundleNode,
)
from polisyos.scientist.nodes.builtins.decide.policy_blueprint_runtime_engine import (
    _method_metric_projection_cache_identity,
)
from polisyos.scientist.nodes.builtins.decide.policy_blueprint_runtime_reporting import (
    _serialize_funnel_outcome,
)
from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
    read_completed_admitted_method_metric_projection,
)
from polisyos.scientist.nodes.builtins.decide.policy_runtime_support import (
    bind_completed_search_candidate_score_reader,
    persist_policy_evaluation_vector_to_store,
)
from polisyos.scientist.nodes.builtins.decide.run_policy_blueprint_runtime import (
    _PolicyRuntimeWorkflowEngine,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_JUDGE_VERDICT_REF,
    ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF,
    ARTIFACT_POLICY_OUTPUT_BUNDLE_REF,
    ARTIFACT_VALIDATION_REPORT_REF,
    ARTIFACT_WELFARE_BUNDLE_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.policy_design.objectives import PolicyEvaluationVector
from polisyos.scientist.policy_design.output import (
    load_policy_artifact_bundle,
    load_replayable_audit_bundle,
)
from polisyos.scientist.policy_design.schema import PolicyCandidateSchema
from polisyos.scientist.policy_design.search import PolicyParameterCodec
from tests.unit.scientist.nodes.builtins.decide.test_policy_runtime_method_metrics import (
    _exercise_public_execute_method_metric_source,
)
from tests.unit.scientist.nodes.test_build_policy_output_bundle import (
    _claim_capable_context,
    _phase3_ready_refs,
)


class _Ad01CasWriterStageTrace:
    """Keep bounded stage timing for one copied Runtime CAS writer context."""

    def __init__(self) -> None:
        self._condition = Condition()
        self._active: dict[int, list[tuple[str, float]]] = {}
        self._completed: list[dict[str, object]] = []
        self._generation = 0

    def start(self, stage: str) -> None:
        with self._condition:
            self._active.setdefault(get_ident(), []).append((stage, time.monotonic()))
            self._generation += 1
            self._condition.notify_all()

    def finish(self, stage: str, outcome: str) -> None:
        finished_at = time.monotonic()
        thread_id = get_ident()
        with self._condition:
            stack = self._active.get(thread_id, [])
            index = next(
                (
                    position
                    for position in range(len(stack) - 1, -1, -1)
                    if stack[position][0] == stage
                ),
                None,
            )
            if index is not None:
                _active_stage, started_at = stack.pop(index)
                if not stack:
                    self._active.pop(thread_id, None)
                self._completed.append(
                    {
                        "stage": stage,
                        "elapsed_ms": round(max(0.0, finished_at - started_at) * 1000, 3),
                        "completion": outcome,
                    }
                )
                del self._completed[:-8]
            self._generation += 1
            self._condition.notify_all()

    def wait_briefly_for_transition(self) -> None:
        """Observe a fast post-timeout completion without delaying the test materially."""
        with self._condition:
            generation = self._generation
            self._condition.wait_for(lambda: self._generation != generation, timeout=0.05)

    def snapshot(self) -> dict[str, object]:
        observed_at = time.monotonic()
        with self._condition:
            active = [
                {
                    "stage": stage,
                    "elapsed_ms": round(max(0.0, observed_at - started_at) * 1000, 3),
                    "state": "active",
                }
                for stack in self._active.values()
                for stage, started_at in stack
            ]
            completed = [dict(row) for row in self._completed]
        return {
            "observation": "observed" if active or completed else "not_observed",
            "active_stages": active,
            "completed_stages": completed,
        }


_AD01_CONTROL_WORKER_DISPATCH_ACTIVE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "ad01_control_worker_dispatch_active", default=False
)
_AD01_CAS_WRITER_STAGE_TRACE: contextvars.ContextVar[_Ad01CasWriterStageTrace | None] = (
    contextvars.ContextVar("ad01_cas_writer_stage_trace", default=None)
)


class _Ad01CasWriterStageMonitor:
    """Observe only selected Python code objects without replacing owner methods."""

    def __init__(self, stages: dict[object, str]) -> None:
        self._stages = stages
        self._monitoring: Any | None = None
        self._tool_id: int | None = None
        self.enabled = False

    def __enter__(self) -> Self:
        monitoring = getattr(sys, "monitoring", None)
        if monitoring is None:
            return self
        tool_id = next(
            (candidate for candidate in range(6) if monitoring.get_tool(candidate) is None),
            None,
        )
        if tool_id is None:
            return self
        events = monitoring.events
        try:
            monitoring.use_tool_id(tool_id, "AD01 CAS writer stage")
            self._monitoring = monitoring
            self._tool_id = tool_id
            monitoring.register_callback(tool_id, events.PY_START, self._on_start)
            monitoring.register_callback(tool_id, events.PY_RETURN, self._on_return)
            monitoring.register_callback(tool_id, events.PY_UNWIND, self._on_unwind)
            for code in self._stages:
                monitoring.set_local_events(tool_id, code, events.PY_START | events.PY_RETURN)
            # PY_UNWIND is global-only. Its callback immediately filters to the
            # three exact code objects and an active copied diagnostic context.
            monitoring.set_events(tool_id, events.PY_UNWIND)
        except (RuntimeError, ValueError):
            self._cleanup()
            return self
        self.enabled = True
        return self

    def __exit__(self, *_: object) -> None:
        self._cleanup()

    def _cleanup(self) -> None:
        monitoring, tool_id = self._monitoring, self._tool_id
        self.enabled = False
        self._monitoring = None
        self._tool_id = None
        if monitoring is None or tool_id is None:
            return
        events = monitoring.events
        with suppress(Exception):
            monitoring.set_events(tool_id, events.NO_EVENTS)
        for code in self._stages:
            with suppress(Exception):
                monitoring.set_local_events(tool_id, code, events.NO_EVENTS)
        for event in (events.PY_START, events.PY_RETURN, events.PY_UNWIND):
            with suppress(Exception):
                monitoring.register_callback(tool_id, event, None)
        with suppress(Exception):
            monitoring.free_tool_id(tool_id)

    def _record(self, code: object, outcome: str) -> None:
        trace = _AD01_CAS_WRITER_STAGE_TRACE.get()
        stage = self._stages.get(code)
        if trace is None or stage is None:
            return
        try:
            if outcome == "started":
                trace.start(stage)
            else:
                trace.finish(stage, outcome)
        except Exception:
            # Diagnostic observation must never alter the Runtime owner path.
            return

    def _on_start(self, code: object, _offset: int) -> None:
        self._record(code, "started")

    def _on_return(self, code: object, _offset: int, _value: object) -> None:
        self._record(code, "returned")

    def _on_unwind(self, code: object, _offset: int, _exception: object) -> None:
        self._record(code, "unwound")


def _launch_with_ad01_cas_failure_diagnostics(
    service: Any,
    prepared: dict[str, Any],
    principal: RuntimePrincipal,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """Report bounded CAS wait details only if the real workflow launch fails."""
    from _helpers import completed_ex_ante_runtime

    from polisyos.core.artifacts.ownership import ArtifactOwnershipIndex
    from polisyos.runtime.http import resilience

    captured: list[dict[str, object]] = []
    total_timeouts = 0
    capture_lock = Lock()
    original = resilience._run_blocking_snapshot
    original_dispatch = completed_ex_ante_runtime.dispatch_one_control_job
    stage_monitor = _Ad01CasWriterStageMonitor(
        {
            FileSystemCAS._put_blob_and_manifest_once.__code__: "cas_put_blob_and_manifest_once",
            FileSystemCAS._record_write_owner.__code__: "cas_record_write_owner",
            ArtifactOwnershipIndex.record_owner.__code__: "ownership_record_owner",
        }
    )

    def dispatch_with_scope(*args: Any, **kwargs: Any) -> Any:
        token = _AD01_CONTROL_WORKER_DISPATCH_ACTIVE.set(True)
        try:
            return original_dispatch(*args, **kwargs)
        finally:
            _AD01_CONTROL_WORKER_DISPATCH_ACTIVE.reset(token)

    def is_target_writer(snapshot: Any, func: Any) -> bool:
        return bool(
            type(snapshot) is resilience._BlockingGuardSnapshot
            and snapshot.dependency_name == "content_addressed_storage"
            and _AD01_CONTROL_WORKER_DISPATCH_ACTIVE.get()
            and type(func) is MethodType
            and getattr(func, "__self__", None) is service._artifact_store
            and getattr(func, "__func__", None) is FileSystemCAS.put_json
        )

    def observe(
        guard: Any,
        snapshot: Any,
        func: Any,
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        nonlocal total_timeouts
        if not is_target_writer(snapshot, func):
            try:
                return original(guard, snapshot, func, *args, **kwargs)
            except Exception as exc:
                if (
                    type(snapshot) is resilience._BlockingGuardSnapshot
                    and snapshot.dependency_name == "content_addressed_storage"
                    and type(exc) is resilience._BlockingDependencyWaitTimeoutError
                ):
                    with capture_lock:
                        total_timeouts += 1
                        if len(captured) < 4:
                            captured.append(
                                {
                                    "phase": "workflow_dispatch_and_source_readback",
                                    "dependency": "content_addressed_storage",
                                    "operation_label": resilience._runtime_cas_operation_label(
                                        func
                                    ),
                                    "blocking_wait": exc.diagnostic(),
                                }
                            )
                raise

        trace = _Ad01CasWriterStageTrace()
        trace_token = _AD01_CAS_WRITER_STAGE_TRACE.set(trace)
        try:
            return original(guard, snapshot, func, *args, **kwargs)
        except Exception as exc:
            if (
                type(snapshot) is resilience._BlockingGuardSnapshot
                and snapshot.dependency_name == "content_addressed_storage"
                and type(exc) is resilience._BlockingDependencyWaitTimeoutError
            ):
                trace.wait_briefly_for_transition()
                with capture_lock:
                    total_timeouts += 1
                    if len(captured) < 4:
                        blocking_wait = exc.diagnostic()
                        captured.append(
                            {
                                "phase": "workflow_dispatch_and_source_readback",
                                "dependency": "content_addressed_storage",
                                "operation_label": resilience._runtime_cas_operation_label(func),
                                "blocking_wait": blocking_wait,
                                "writer_stages": trace.snapshot(),
                            }
                        )
            raise
        finally:
            _AD01_CAS_WRITER_STAGE_TRACE.reset(trace_token)

    with stage_monitor, monkeypatch.context() as launch_patch:
        launch_patch.setattr(resilience, "_run_blocking_snapshot", observe)
        launch_patch.setattr(
            completed_ex_ante_runtime, "dispatch_one_control_job", dispatch_with_scope
        )
        try:
            return launch_completed_ex_ante_source(
                service,
                prepared,
                principal,
                control_plane_transition="legacy_shadow",
            )
        except Exception:
            with capture_lock:
                events = captured.copy()
                omitted_timeout_count = total_timeouts - len(events)
            if events:
                print(
                    "AD01_CAS_WAIT_TIMEOUT "
                    + json.dumps(
                        {
                            "events": events,
                            "omitted_timeout_count": omitted_timeout_count,
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    flush=True,
                )
            raise


def _ad01_probe_owner_stage(entered: Event, release: Event) -> None:
    entered.set()
    if not release.wait(timeout=5):
        raise TimeoutError("diagnostic probe was not released")


def _ad01_probe_writer_stage(entered: Event, release: Event) -> None:
    _ad01_probe_owner_stage(entered, release)


def test_ad01_writer_stage_monitor_observes_copied_worker_context() -> None:
    from concurrent.futures import ThreadPoolExecutor

    trace = _Ad01CasWriterStageTrace()
    monitor = _Ad01CasWriterStageMonitor(
        {
            _ad01_probe_writer_stage.__code__: "cas_put_blob_and_manifest_once",
            _ad01_probe_owner_stage.__code__: "ownership_record_owner",
        }
    )
    with monitor:
        if not monitor.enabled:
            pytest.skip("sys.monitoring has no available local tool id")
        entered, release = Event(), Event()
        token = _AD01_CAS_WRITER_STAGE_TRACE.set(trace)
        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                copied_context = contextvars.copy_context()
                future = executor.submit(
                    copied_context.run, _ad01_probe_writer_stage, entered, release
                )
                assert entered.wait(timeout=1)
                active = trace.snapshot()
                assert [row["stage"] for row in active["active_stages"]] == [
                    "cas_put_blob_and_manifest_once",
                    "ownership_record_owner",
                ]
                release.set()
                future.result(timeout=1)
                completed = trace.snapshot()
        finally:
            release.set()
            _AD01_CAS_WRITER_STAGE_TRACE.reset(token)

    assert completed["active_stages"] == []
    assert [row["stage"] for row in completed["completed_stages"]] == [
        "ownership_record_owner",
        "cas_put_blob_and_manifest_once",
    ]
    assert all(row["completion"] == "returned" for row in completed["completed_stages"])


def test_real_completed_owner_is_reselected_for_current_vector_write(
    runtime_api_env: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime_api_env["app"].state._control_service
    stop_embedded_control_worker(service)
    store = service._artifact_store
    tenant, cell = runtime_api_env["tenant_a"], runtime_api_env["cell_a"]
    principal = RuntimePrincipal.from_user_claims(build_fixture_identity_claims())
    assert principal.authenticated and principal.fixture_identity
    assert (principal.tenant_id, principal.cell_id) == (tenant, cell)
    with tenant_scope(None, tenant_id=tenant, cell_id=cell):
        prepared = _exercise_public_execute_method_metric_source(
            tmp_path / "source",
            monkeypatch,
            artifact_store=store,
            prepare_only=True,
            state_vector_source=True,
        )
    completed = _launch_with_ad01_cas_failure_diagnostics(service, prepared, principal, monkeypatch)
    with tenant_scope(None, tenant_id=tenant, cell_id=cell):
        read = read_completed_admitted_method_metric_projection(
            store,
            owner=service,
            source_run_id=completed["launch"].run_id,
            candidate_ref=prepared["candidate_ref"],
            tenant_id=tenant,
            cell_id=cell,
        )
        assert read.status == "selected" and read.basis is not None
        # Safety bypass is confined to this synthetic association witness; it proves no grounding.
        monkeypatch.setattr(
            policy_runtime_support,
            "_production_policy_evaluation_safety_blockers",
            lambda **kwargs: [],
        )
        backend = policy_runtime_support.ProductionPolicyEvaluationBackend().with_method_metric_projection_basis(
            basis=read.basis, candidate_ref=prepared["candidate_ref"]
        )
        artifact = backend.evaluate(
            prepared["candidate"],
            fidelity="selection",
            simulation_metrics={},
            uncertainty=None,
            distributional_report=None,
            causal_effect_report=None,
            cross_graph_profile=None,
            governance_report=None,
        )
        ref = persist_policy_evaluation_vector_to_store(
            store,
            candidate_ref=prepared["candidate_ref"],
            evaluation_vector=artifact.evaluation_vector,
            completed_projection_basis=read.basis,
            completed_projection_binding=artifact.completed_projection_binding,
        )
        assert ref.manifest_profile_sha256 is not None
        roles = {edge.role for edge in store.get_manifest(ref).inputs}
        assert {
            "completed_projection_source_candidate",
            "completed_projection_source_state",
            "completed_projection_vector",
        } <= roles


def test_default_workflow_without_design_signal_keeps_candidate_result_in_legacy_shadow(
    runtime_api_env: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default DAG can emit a candidate result without promoting its authority."""
    service = runtime_api_env["app"].state._control_service
    stop_embedded_control_worker(service)
    store = service._artifact_store
    tenant, cell = runtime_api_env["tenant_a"], runtime_api_env["cell_a"]
    principal = RuntimePrincipal.from_user_claims(build_fixture_identity_claims())
    assert principal.authenticated and principal.fixture_identity
    assert (principal.tenant_id, principal.cell_id) == (tenant, cell)
    with tenant_scope(None, tenant_id=tenant, cell_id=cell):
        prepared = _exercise_public_execute_method_metric_source(
            tmp_path / "default-source",
            monkeypatch,
            artifact_store=store,
            prepare_only=True,
            state_vector_source=True,
        )
    request = selected_ex_ante_request(prepared, control_plane_transition="legacy_shadow")
    params = dict(request.params)
    params.pop("workflow_id")
    request = request.model_copy(update={"params": params})
    launch, job = launch_completed_workflow(service, request, principal)

    assert job.state == "completed" and job.progress["phase"] == "legacy_workflow_shadow"
    assert job.progress["authority_path"] == "legacy_shadow"
    approval_projection = job.progress.get("approval_projection")
    assert isinstance(approval_projection, dict)
    assert approval_projection.get("state") == "candidate_only"
    assert approval_projection.get("eligible") is False
    assert "legacy_shadow_candidate_only" in approval_projection.get("reasons", [])
    from polisyos.core.contracts.runtime import GraphMethodExecutionSelection

    assert job.method_execution_selection is not None
    job_selection = GraphMethodExecutionSelection.model_validate(job.method_execution_selection)
    assert job_selection.run_id == launch.run_id
    assert job_selection.source_candidate_ref == prepared["candidate_ref"]
    with tenant_scope(None, tenant_id=tenant, cell_id=cell):
        selected = service.get_method_execution_selection(
            run_id=launch.run_id, tenant_id=tenant, cell_id=cell
        )
        state_ref = service._legacy_scientist_final_state_ref(job=job)
        assert state_ref is not None
        final_state = validate_core_model_json_artifact(ExperimentState, store, state_ref)
    assert final_state.params["workflow_id"] == "scientist_default"
    assert selected == job_selection
    assert job_selection.metric_verification_status == "verified"
    assert (
        final_state.artifacts_index["simulation_result_ref"] == job_selection.simulation_result_ref
    )
    assert (
        final_state.artifacts_index["method_execution_bundle_ref"]
        == job_selection.method_execution_bundle_ref
    )
    assert (
        final_state.artifacts_index["method_metric_binding_set_ref"]
        == job_selection.method_metric_binding_set_ref
    )


def test_measured_zero_is_not_an_empty_or_partial_funnel_approval(
    runtime_api_env: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = runtime_api_env["app"].state._control_service
    stop_embedded_control_worker(service)
    store = service._artifact_store
    tenant, cell = runtime_api_env["tenant_a"], runtime_api_env["cell_a"]
    principal = RuntimePrincipal.from_user_claims(build_fixture_identity_claims())
    baseline = (10.0, 20.0)
    # Nonidentical rows with offsets +2 and -2. The numerical owner has to
    # compute a zero mean of real changes rather than inherit a zero input.
    with tenant_scope(None, tenant_id=tenant, cell_id=cell):
        prepared = _exercise_public_execute_method_metric_source(
            tmp_path / "zero-source",
            monkeypatch,
            artifact_store=store,
            prepare_only=True,
            state_vector_source=True,
            baseline_values=baseline,
            scenario_values=(12.0, 18.0),
        )
    completed = _launch_with_ad01_cas_failure_diagnostics(service, prepared, principal, monkeypatch)
    source_run_id = completed["launch"].run_id
    candidate, candidate_ref = prepared["candidate"], prepared["candidate_ref"]
    _assert_zero_funnel_projection(
        service, candidate, candidate_ref, source_run_id, tenant, cell, monkeypatch
    )


def _assert_zero_search_candidate_score(
    ctx: ExecutionContext,
    source: CompletedExAnteCandidateSource,
    vector_ref: ArtifactRef,
    candidate: PolicyCandidateSchema,
) -> MethodMetricCandidateScore:
    vector = validate_core_model_json_artifact(PolicyEvaluationVector, ctx.store, vector_ref)
    candidate_hash = candidate.candidate_hash()
    reader = bind_completed_search_candidate_score_reader(ctx)
    assert reader is not None
    score = reader(source, vector_ref, candidate_hash, vector)
    assert score.status == "selected", score.limitations
    assert score.candidate_ref == source.candidate_ref and score.source_vector_ref == vector_ref
    assert score.minimized_score == score.maximizing_coordinate == 0.0
    assert score.authority_status == "candidate_only" and score.revalidation_required

    wrong_profile = vector_ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "0" * 64})
    assert reader(source, wrong_profile, candidate_hash, vector).limitations == (
        "search_completed_source_selection_mismatch",
    )
    assert reader(source, vector_ref, "sha256:" + "0" * 64, vector).status == "invalid"
    altered = vector.model_copy(update={"candidate_id": "unrelated"})
    assert reader(source, vector_ref, candidate_hash, altered).status == "invalid"

    foreign_contract_reader = bind_completed_search_candidate_score_reader(
        ctx, comparison_contract_sha256="0" * 64
    )
    assert foreign_contract_reader is not None
    mismatched = foreign_contract_reader(source, vector_ref, candidate_hash, vector)
    assert mismatched.status == "verification_missing" and mismatched.minimized_score is None
    missing_source = source.model_copy(update={"source_run_id": source.source_run_id + "-missing"})
    assert (
        reader(missing_source, vector_ref, candidate_hash, vector).status == "verification_missing"
    )
    assert (
        bind_completed_search_candidate_score_reader(
            replace(ctx, method_metric_selection_owner=None)
        )
        is None
    )
    return score


def _assert_search_run_and_tell_use_completed_source(
    ctx: ExecutionContext,
    source: CompletedExAnteCandidateSource,
    vector_ref: ArtifactRef,
    candidate: PolicyCandidateSchema,
    selected: MethodMetricCandidateScore,
    manifest_path: Path,
) -> None:
    vector = validate_core_model_json_artifact(PolicyEvaluationVector, ctx.store, vector_ref)
    assert selected.comparison_contract_sha256 is not None
    reader = bind_completed_search_candidate_score_reader(
        ctx, comparison_contract_sha256=selected.comparison_contract_sha256
    )
    assert reader is not None
    stage = {
        "simulation_results": {},
        "feedback": {"verdict": "APPROVE"},
        "completed_ex_ante_candidate_source": source.model_dump(mode="json"),
        "candidate_ref": source.candidate_ref.model_dump(mode="json"),
        "policy_evaluation_ref": vector_ref.model_dump(mode="json"),
        "policy_evaluation": vector.model_dump(mode="json"),
    }
    context = {"candidate_template": candidate.as_search_payload()}
    # The same retained source accompanies the exact original candidate and
    # a distinct policy candidate that differs on one real typed field.
    axis = "max_expected_harm_score"
    original_value = candidate.expected_harm_envelope.max_expected_harm_score
    assert original_value == 0.0
    space = SearchSpace(
        bounds=[ParameterBounds(name=axis, lower=0, upper=1, dtype=ParameterType.INTEGER)]
    )
    codec = PolicyParameterCodec({axis: f"expected_harm_envelope.{axis}"}, {axis: original_value})
    objective = CompositeObjective(
        [_ConfiguredSearchMetricObjective("separate_metric", "minimize", expected_unit="value")]
    )
    assert ctx.run.trace_path is not None
    run_dir = ctx.run.trace_path.parent

    for route in ("run", "tell"):
        adapter = StrategyAdapter(
            RandomSearchStrategy(space, seed=1), space, codec=codec, canonical_template=candidate
        )
        registry_root = run_dir / f"{route}-candidate-source-registry"
        controller = SearchController(
            config=SearchConfig(
                stopping=MaxIterations(2),
                objective=objective,
                max_iterations_hard_limit=2,
                pareto_registry=ParetoRegistry(registry_root, source_store=ctx.store),
                completed_candidate_score_reader=reader,
            ),
            candidate_generator=adapter,
            stage_a_evaluator=lambda _candidate, _context: (0.0, True),
            stage_b_evaluator=lambda _candidate, _context: deepcopy(stage),
        )
        if route == "run":
            result = controller.run(context)
        else:
            service = LegacySearchServiceAdapter(controller)
            envelope = EvaluationBundle(
                objective_value=None, is_promising=True, stage_b_result=stage
            ).model_dump_json(exclude_unset=True)
            for _ in range(2):
                [proposal] = service.ask(goal=None, search_space=None, context=context)
                service.tell(proposal.candidate_id, EvaluationBundle.model_validate_json(envelope))
            result = service.snapshot()

        exact, changed = result.history
        assert exact.candidate_proposal is not None and changed.candidate_proposal is not None
        assert policy_candidate_hash(exact.candidate_proposal) == candidate.candidate_hash()
        assert policy_candidate_hash(changed.candidate_proposal) != candidate.candidate_hash()
        assert result.stage_b_evaluations == 2
        assert result.candidate_grade_scores is not None
        assert result.candidate_grade_scores[exact.iteration] == selected
        mismatched = result.candidate_grade_scores[changed.iteration]
        assert mismatched.status == "invalid" and mismatched.minimized_score is None
        assert result.best_candidate is None and not result.pareto_front
        assert all(row.policy_evaluation_status == "source_unverified" for row in result.history)
        assert all(
            not evaluation.is_valid
            for evaluation in adapter.completed_run_evaluations(result.history)
        )
        fresh_registry = ParetoRegistry(registry_root, source_store=ctx.store)
        entry = fresh_registry.get_snapshot(result.search_id).entries[candidate.candidate_hash()]
        assert entry.seed_only and entry.evaluation_ref == vector_ref
        assert not entry.view_membership

        held = manifest_path.with_suffix(manifest_path.suffix + ".withheld")
        manifest_path.rename(held)
        try:
            fresh = LegacySearchServiceAdapter(controller).snapshot()
            assert fresh.candidate_grade_scores is not None
            withdrawn = fresh.candidate_grade_scores[exact.iteration]
            assert withdrawn.status == "verification_missing" and withdrawn.minimized_score is None
            assert fresh.stage_b_evaluations == result.stage_b_evaluations
        finally:
            held.rename(manifest_path)
        recovered = LegacySearchServiceAdapter(controller).snapshot()
        assert recovered.candidate_grade_scores == result.candidate_grade_scores
        assert recovered.stage_b_evaluations == result.stage_b_evaluations


def _assert_zero_funnel_projection(
    service: Any,
    candidate: PolicyCandidateSchema,
    candidate_ref: ArtifactRef,
    source_run_id: str,
    tenant: str,
    cell: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = service._artifact_store
    monkeypatch.setattr(
        policy_runtime_support,
        "_production_policy_evaluation_safety_blockers",
        lambda **_: (),
    )
    with tenant_scope(None, tenant_id=tenant, cell_id=cell):
        projection = read_completed_admitted_method_metric_projection(
            store,
            owner=service,
            source_run_id=source_run_id,
            candidate_ref=candidate_ref,
            tenant_id=tenant,
            cell_id=cell,
        )
        assert projection.status == "selected" and projection.basis is not None, (
            projection.limitations
        )
        (observation,) = projection.basis.observations
        assert observation.value == 0.0
        assert observation.metric_unit_id == "value"
        assert observation.output_ref is not None
        selected_vector_ref = projection.basis.projection_vector_ref.materialize()
        missing = read_completed_admitted_method_metric_projection(
            store,
            owner=service,
            source_run_id=source_run_id + "-missing",
            candidate_ref=candidate_ref,
            tenant_id=tenant,
            cell_id=cell,
        )
        assert missing.status == "verification_missing" and missing.basis is None

        backend = policy_runtime_support.ProductionPolicyEvaluationBackend()
        backend.with_method_metric_projection_basis(
            basis=projection.basis, candidate_ref=candidate_ref
        )
        context = {
            "store": store,
            "policy_candidate_schema": candidate,
            "policy_candidate_ref": candidate_ref,
            "run_id": "fun-02-measured-zero",
            "pinned_input_signature": "fun-02-measured-zero",
            "simulation_metrics": {"policy_value": 0.2},
            "uncertainty_envelope": UncertaintyEnvelope.from_partial(
                {
                    risk: UncertaintyEstimate(
                        level=0.2,
                        source="controlled candidate routing context",
                        quantification_method="fixture_routing_proxy",
                        is_reducible=False,
                    )
                    for risk in (UncertaintyType.STATISTICAL, UncertaintyType.TRANSPORT)
                }
            ),
            "_funnel_method_metric_projection_basis": projection.basis,
            "_funnel_method_metric_projection_identity": _method_metric_projection_cache_identity(
                projection,
                requested_source_run_id=source_run_id,
                tenant_id=tenant,
                cell_id=cell,
                request_status="requested",
            ),
            "_funnel_method_metric_source_request_status": "requested",
            "_funnel_method_metric_score_required": True,
        }
        medium = Level3MediumFidelity(
            workflow_engine=_PolicyRuntimeWorkflowEngine(fidelity="medium", backend=backend)
        )
        full = Level4FullFidelity(
            workflow_engine=_PolicyRuntimeWorkflowEngine(fidelity="full", backend=backend)
        )
        payload = {
            "candidate_id": candidate.candidate_id,
            "semantic": {"objectives": [{"name": observation.objective_id}]},
        }
        full_funnel = FunnelOrchestrator([full])
        zero = full_funnel.as_stage_b_callable()(payload, context)
        empty = FunnelOrchestrator([full], max_level=3).as_stage_b_callable()(payload, context)
        partial = FunnelOrchestrator([medium, full], max_level=3).as_stage_b_callable()(
            payload, context
        )
        unbound = FunnelOrchestrator(
            [
                Level4FullFidelity(
                    workflow_engine=_PolicyRuntimeWorkflowEngine(
                        fidelity="full",
                        backend=policy_runtime_support.ProductionPolicyEvaluationBackend(),
                    )
                )
            ]
        ).as_stage_b_callable()(
            payload,
            {
                **context,
                "simulation_metrics": {"policy_value": 0.0, "gdp_change": 0.0},
                "_funnel_method_metric_projection_basis": None,
                "_funnel_method_metric_projection_identity": _method_metric_projection_cache_identity(
                    missing,
                    requested_source_run_id=source_run_id + "-missing",
                    tenant_id=tenant,
                    cell_id=cell,
                    request_status="requested",
                ),
            },
        )
        assert unbound["objective_value"] is None
        assert not unbound["is_promising"]
        assert unbound["_funnel_result"].score_status is ObjectiveScoreStatus.NOT_ESTABLISHED

        cases = (
            (zero, "complete", "evaluated", "APPROVE", 0.0),
            (empty, "defer", "not_evaluated", "NOT_EVALUATED", None),
            (partial, "defer", "partial", "DEFER", 0.0),
        )
        for output, action, status, verdict, value in cases:
            assert output["feedback"]["verdict"] == verdict, {
                "score": output["objective_value"],
                "blocking_reasons": output["feedback"].get("blocking_reasons"),
                "issues": output["feedback"].get("issues"),
                "selected_objective_admission": output["feedback"].get(
                    "selected_objective_admission"
                ),
            }
            assert output["feedback"]["funnel_evaluation_status"] == status
            assert output["feedback"]["funnel_action"] == action
            assert output["objective_value"] == value
            assert output["is_promising"] is (verdict == "APPROVE")

        assert empty["_funnel_outcome"].trace == []
        assert partial["feedback"]["stage_verdict"] == "APPROVE"
        assert set(partial["_funnel_outcome"].stage_results) == {3}
        for output in (zero, partial):
            stage = output["_funnel_result"]
            assert stage.score_status is ObjectiveScoreStatus.AVAILABLE
            assert stage.score_admission.recomputed_assessment.source_unit_bindings == (
                (observation.objective_id, "value"),
            )
            assert stage.feedback["verdict"] == "APPROVE"
            assert stage.executed_work_packet_status == "available"
            assert "policy_runtime_work_packet_rejection_reason" not in stage.feedback
            assert stage.executed_work_packet_ref is not None
            fresh_store = FileSystemCAS.open_existing_read_only(store.root)
            packet = FunnelExecutedWorkPacket.model_validate(
                load_core_json_artifact(fresh_store, stage.executed_work_packet_ref)
            )
            result_manifest = fresh_store.get_manifest(packet.source_result_ref)
            assert any(
                edge.role == "completed_projection_vector"
                and edge.artifact_id == selected_vector_ref.artifact_id
                and edge.manifest_profile_sha256 == selected_vector_ref.manifest_profile_sha256
                for edge in result_manifest.inputs
            )
            assert not _policy_evaluation_vector_source_chain_matches_store(
                fresh_store, packet.source_result_ref, candidate_ref, candidate.candidate_id
            )
            if output is zero:
                source_edge = next(
                    edge
                    for edge in result_manifest.inputs
                    if edge.role == "completed_projection_vector"
                )
                other_edge = next(
                    edge
                    for edge in result_manifest.inputs
                    if edge.role == "completed_projection_source_state"
                )
                ticket = full_funnel._resolve_ticket(packet.ticket_id)
                retained_vector = load_core_json_artifact(fresh_store, packet.source_result_ref)
                unaffected = [edge for edge in result_manifest.inputs if edge != source_edge]
                for inputs in (
                    unaffected,
                    [*unaffected, other_edge.model_copy(update={"role": source_edge.role})],
                ):
                    alternate_ref = store.put_json(
                        retained_vector,
                        PutOptions(
                            kind=result_manifest.kind,
                            media_type=result_manifest.media_type,
                            schema=result_manifest.artifact_schema,
                            inputs=inputs,
                        ),
                        canon_spec=CanonSpec(forbid_floats=False, exclude_none=False),
                        return_selected_profile=True,
                    )
                    assert alternate_ref.artifact_id == packet.source_result_ref.artifact_id
                    assert (
                        alternate_ref.manifest_profile_sha256
                        != packet.source_result_ref.manifest_profile_sha256
                    )
                    alternate_packet_ref = (
                        policy_runtime_support.persist_funnel_executed_work_packet(
                            store, packet.model_copy(update={"source_result_ref": alternate_ref})
                        )
                    )
                    refused = replace(
                        stage,
                        executed_work_packet_ref=alternate_packet_ref,
                        feedback=dict(stage.feedback),
                    )
                    assert full_funnel._admit_executed_work_packet(ticket, refused, 4) is None
                    assert refused.executed_work_packet_status == "rejected"
                    assert refused.feedback["policy_runtime_work_packet_rejection_reason"] == (
                        "work_packet_binding_mismatch"
                    )
        (registry_edge,) = [
            edge
            for edge in store.get_manifest(candidate_ref).inputs
            if edge.role == "world_model_registry"
        ]
        registry_manifest = store.get_manifest_by_profile(
            registry_edge.artifact_id, registry_edge.manifest_profile_sha256
        )
        registry_ref = ArtifactRef(
            artifact_id=registry_edge.artifact_id,
            kind=registry_manifest.kind,
            media_type=registry_manifest.media_type,
            manifest_profile_sha256=registry_edge.manifest_profile_sha256,
        )
        score_context = ExecutionContext(
            store=store,
            run=RunContext.start(
                store=store, registry_bundle=registry_ref, tenant_id=tenant, cell_id=cell
            ),
            logger=logging.getLogger(__name__),
            method_metric_selection_owner=service,
        )
        source = CompletedExAnteCandidateSource(
            source_run_id=source_run_id, candidate_ref=candidate_ref
        )
        selected = _assert_zero_search_candidate_score(
            score_context, source, selected_vector_ref, candidate
        )
        _assert_search_run_and_tell_use_completed_source(
            score_context,
            source,
            selected_vector_ref,
            candidate,
            selected,
            store._manifest_path_for_ref(
                selected_vector_ref.artifact_id, selected_vector_ref.manifest_profile_sha256
            ),
        )
        welfare_ref, ambiguity_ref = _phase3_ready_refs(store)
        for output, action, status, _, value in cases:
            wire = _serialize_funnel_outcome(output["_funnel_outcome"])
            assert wire["final_action"] == action
            assert wire["evaluation_status"] == status
            run_id = f"fun02-actual-audit-{status}-{uuid4().hex}"
            ctx = _claim_capable_context(
                ExecutionContext(
                    store=store,
                    run=RunContext.start(store=store, registry_bundle=registry_ref, run_id=run_id),
                    logger=logging.getLogger(__name__),
                )
            )
            state = ExperimentState(
                run_id=run_id,
                params={
                    "policy_mode": True,
                    "policy_candidate_ref": candidate_ref.model_dump(mode="json"),
                    "policy_evaluation": zero["feedback"]["policy_evaluation"],
                    "funnel_outcome": wire,
                },
                artifacts_index={
                    ARTIFACT_WELFARE_BUNDLE_REF: welfare_ref,
                    ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF: ambiguity_ref,
                },
            )
            built = BuildPolicyOutputBundleNode().execute(
                ctx, ExperimentState.model_validate_json(state.model_dump_json())
            )
            # Candidate-only output keeps its replayable audit while withholding
            # Phase-5 publication and judge authority.
            assert built.status == "ok", built.error
            assert ARTIFACT_POLICY_OUTPUT_BUNDLE_REF in built.state.artifacts_index
            assert ARTIFACT_VALIDATION_REPORT_REF not in built.state.artifacts_index
            assert ARTIFACT_JUDGE_VERDICT_REF not in built.state.artifacts_index
            assert any(
                event.code == "policy_output_bundle.candidate_only_not_published"
                and event.attrs.get("publication_authorization") == "not_established"
                for event in built.events
            )
            bundle_ref = built.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF]
            bundle = load_policy_artifact_bundle(fresh_store, bundle_ref)
            audit = load_replayable_audit_bundle(fresh_store, bundle.replayable_audit_bundle_ref)
            recorded = audit.runtime_params_snapshot["funnel_outcome"]
            assert recorded == wire
            assert recorded["final_action"] == action
            assert recorded["evaluation_status"] == status
            assert (
                recorded["trace"][-1]["objective_value"] if recorded["trace"] else None
            ) == value
            assert "policy_promotion_result" not in audit.runtime_params_snapshot
