from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.ownership import ArtifactOwnershipError
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.security.access_scope import AccessScope
from polisyos.core.security.identity import PIIAccessLevel, PolicyOSRole
from polisyos.core.security.tenant_context import (
    reset_current_access_scope,
    set_current_access_scope,
    tenant_scope,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    INPUT_GRAPH_PRIOR_BUNDLE_REF,
    INPUT_REGISTRY_BUNDLE_REF,
    INPUT_TRINITY_BUNDLE_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.workflows.builder import (
    _artifact_ref_or_none,
    _resolve_store,
    build_default_registry,
    build_execution_context,
    run_causal_full_workflow,
    run_default_workflow,
    run_discovery_workflow,
    run_policy_design_workflow,
    run_policy_verified_workflow,
)


def _ref(seed: str, kind: str = "scientist.test") -> ArtifactRef:
    return ArtifactRef(
        artifact_id=ArtifactID.model_validate(f"sha256:{seed * 64}"),
        kind=kind,
        media_type="application/json",
    )


@pytest.fixture
def runner_context(tmp_path) -> Iterator[ExecutionContext]:
    """Keep metadata propagation attached to a real persisted run owner."""
    store = FileSystemCAS(tmp_path / "runner-context")
    context = build_execution_context(
        store,
        build_default_registry(store),
        run_id="R_runner_context",
    )
    try:
        yield context
    finally:
        context.run.suspend_for_resume()


def test_policy_workflow_rejects_mismatched_graph_prior_refs_before_execution(tmp_path) -> None:
    state = ExperimentState(
        run_id="R_policy_pin_mismatch",
        params={
            "policy_mode": True,
            "graph_prior_bundle_ref": _ref("1", "scientist.graph_prior_bundle").model_dump(
                mode="json"
            ),
        },
        inputs={
            INPUT_GRAPH_PRIOR_BUNDLE_REF: _ref("2", "scientist.graph_prior_bundle"),
        },
    )

    with pytest.raises(ValueError, match="graph_prior_bundle_ref"):
        run_policy_design_workflow(
            state,
            store=FileSystemCAS(tmp_path),
        )


@pytest.mark.parametrize(
    ("runner", "workflow_id"),
    [
        (run_default_workflow, "scientist_default"),
        (run_policy_verified_workflow, "scientist_policy_verified"),
    ],
)
def test_non_policy_workflows_reject_mismatched_registry_refs_before_execution(
    tmp_path,
    runner,
    workflow_id: str,
) -> None:
    state = ExperimentState(
        run_id=f"R_{workflow_id}",
        params={
            "registry_bundle_ref": _ref("1", "core.registry_bundle").model_dump(mode="json"),
        },
        inputs={
            INPUT_REGISTRY_BUNDLE_REF: _ref("2", "core.registry_bundle"),
        },
    )

    with pytest.raises(ValueError, match="registry_bundle_ref"):
        runner(
            state,
            store=FileSystemCAS(tmp_path),
        )


def test_default_workflow_accepts_injected_store_factory_and_quota_registry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    runner_context: ExecutionContext,
) -> None:
    state = ExperimentState(run_id="R_provider_builder")
    store = FileSystemCAS(tmp_path)
    registry_bundle_ref = _ref("a", "core.registry_bundle")
    enforcer = MagicMock()
    quota_registry = SimpleNamespace(get_enforcer=lambda tenant_id: enforcer)
    store_factory = MagicMock(return_value=store)
    lock = SimpleNamespace(release=MagicMock())
    execution_result = MagicMock(report=MagicMock(status="ok"), state=state)
    executor = MagicMock()
    executor.execute.return_value = execution_result

    import polisyos.scientist.orchestration.workflows.builder as builder

    def _unexpected_quota_registry():
        raise AssertionError("global quota registry fallback should not run")

    monkeypatch.setattr(builder, "_build_quota_registry", _unexpected_quota_registry)
    monkeypatch.setattr(builder, "build_default_registry", lambda _store: registry_bundle_ref)
    monkeypatch.setattr(builder, "_ensure_snapshot_bind", lambda _state: None)
    monkeypatch.setattr(builder, "acquire_run_lock", lambda *args, **kwargs: lock)
    monkeypatch.setattr(
        builder,
        "build_execution_context",
        lambda *args, **kwargs: runner_context,
    )
    monkeypatch.setattr(builder, "build_registry_with_builtin_nodes", lambda: object())
    monkeypatch.setattr(builder, "CASCheckpointHook", lambda *args, **kwargs: object())
    monkeypatch.setattr(builder, "WorkflowExecutor", lambda *args, **kwargs: executor)
    monkeypatch.setattr(builder, "default_workflow_spec", lambda: object())
    monkeypatch.setattr(builder, "get_current_tenant_id_or_none", lambda: "tenant-fixture")

    result = run_default_workflow(
        state,
        store_factory=store_factory,
        quota_registry=quota_registry,
        foundry=object(),
    )

    assert result is execution_result
    store_factory.assert_called_once_with()
    enforcer.check_run_start.assert_called_once_with()
    enforcer.record_run_start.assert_called_once_with()
    enforcer.record_run_end.assert_called_once_with()
    lock.release.assert_called_once_with()


def test_build_execution_context_uses_access_scope_tenant_when_tenant_scope_absent(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path)
    access_scope = AccessScope(
        tenant_id="tenant-a",
        cell_id="cell-a",
        principal_type="user",
        user_sub="alice",
        roles=frozenset({PolicyOSRole.ADMIN}),
        max_pii_tier=PIIAccessLevel.NONE,
        mfa_verified=True,
    )

    token = set_current_access_scope(access_scope)
    try:
        ctx = build_execution_context(
            store,
            build_default_registry(store),
            run_id="R_access_scope_tenant",
        )
    finally:
        reset_current_access_scope(token)

    assert ctx.run.tenant_id == "tenant-a"
    assert ctx.run.cell_id == "cell-a"
    assert ctx.run.run_manifest.tenant_id == "tenant-a"
    assert ctx.run.run_manifest.cell_id == "cell-a"
    ctx.run.suspend_for_resume()


def test_build_execution_context_resumes_persisted_metadata_with_selected_registry(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path)
    registry_ref = build_default_registry(store)
    assert registry_ref.manifest_profile_sha256 is not None
    assert store.verify(registry_ref).ok
    context = build_execution_context(store, registry_ref, run_id="R_selected_registry")
    context.run.update_manifest(execution_profile="research", control_job_id="job-123")
    started_at = context.run.run_manifest.started_at
    context.run.suspend_for_resume()

    resumed = build_execution_context(
        FileSystemCAS(tmp_path),
        registry_ref,
        run_id="R_selected_registry",
        resume_run_dir=tmp_path / "runs" / "R_selected_registry",
    )
    assert resumed.run.run_manifest.started_at == started_at
    assert resumed.run.run_manifest.execution_profile == "research"
    assert resumed.run.run_manifest.control_job_id == "job-123"
    resumed.run.suspend_for_resume()


def test_build_execution_context_resume_requires_the_original_selected_registry(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    registry_ref = build_default_registry_bundle(store).bundle_ref
    assert registry_ref.manifest_profile_sha256 is None
    context = build_execution_context(store, registry_ref, run_id="R_unbound_registry")
    context.run.suspend_for_resume()

    with pytest.raises(ValueError, match="run_resume_registry_profile_not_established"):
        build_execution_context(
            FileSystemCAS(tmp_path),
            registry_ref,
            run_id="R_unbound_registry",
            resume_run_dir=tmp_path / "runs" / "R_unbound_registry",
        )


@pytest.mark.parametrize(
    "assembly_stage", ["metrics_factory", "default_metrics", "claim_owner", "context_constructor"]
)
def test_context_assembly_failure_releases_the_resumed_run_owner(
    tmp_path, monkeypatch: pytest.MonkeyPatch, assembly_stage: str
) -> None:
    import polisyos.scientist.orchestration.workflows.builder as builder

    store = FileSystemCAS(tmp_path)
    registry_ref = build_default_registry(store)
    context = build_execution_context(store, registry_ref, run_id="R_context_assembly")
    context.run.suspend_for_resume()
    run_dir = tmp_path / "runs" / "R_context_assembly"

    def fail_assembly(*_args, **_kwargs):
        raise RuntimeError(f"assembly failed: {assembly_stage}")

    with monkeypatch.context() as patch:
        if assembly_stage != "metrics_factory":
            attribute = {
                "default_metrics": "_default_engine_metrics",
                "claim_owner": "build_default_claim_ledger_owner",
                "context_constructor": "ClaimCapableExecutionContext",
            }[assembly_stage]
            patch.setattr(builder, attribute, fail_assembly)
        with pytest.raises(RuntimeError, match=f"assembly failed: {assembly_stage}"):
            build_execution_context(
                FileSystemCAS(tmp_path),
                registry_ref,
                run_id="R_context_assembly",
                resume_run_dir=run_dir,
                engine_metrics_factory=fail_assembly
                if assembly_stage == "metrics_factory"
                else None,
            )

    resumed = build_execution_context(
        FileSystemCAS(tmp_path),
        registry_ref,
        run_id="R_context_assembly",
        resume_run_dir=run_dir,
    )
    resumed.run.suspend_for_resume()


@pytest.mark.parametrize("primary_kind", ["exception", "keyboard_interrupt", "cancelled"])
def test_context_setup_preserves_primary_after_real_suspend_release_then_error(
    tmp_path, monkeypatch: pytest.MonkeyPatch, primary_kind: str
) -> None:
    """A secondary cleanup failure cannot replace the actual setup interruption."""
    import polisyos.scientist.orchestration.workflows.builder as builder

    primary = {
        "exception": RuntimeError("actual setup failure"),
        "keyboard_interrupt": KeyboardInterrupt("actual setup interruption"),
        "cancelled": asyncio.CancelledError("actual setup cancellation"),
    }[primary_kind]
    cleanup = OSError("suspend failed after releasing the actual Core lease")
    store = FileSystemCAS(tmp_path)
    registry_ref = build_default_registry(store)
    run_id = "R_context_cleanup_primary"
    initial = build_execution_context(store, registry_ref, run_id=run_id)
    initial.run.suspend_for_resume()
    run_dir = tmp_path / "runs" / run_id
    real_suspend = builder.RunContext.suspend_for_resume
    released = []

    def fail_setup():
        raise primary

    def release_then_error(run):
        real_suspend(run)
        released.append(run)
        raise cleanup

    with monkeypatch.context() as patch:
        patch.setattr(builder.RunContext, "suspend_for_resume", release_then_error)
        with pytest.raises(type(primary)) as caught:
            build_execution_context(
                FileSystemCAS(tmp_path),
                registry_ref,
                run_id=run_id,
                resume_run_dir=run_dir,
                engine_metrics_factory=fail_setup,
            )
        assert caught.value is primary
        assert "execution_context_suspend_failed: OSError" in getattr(primary, "__notes__", ())
        assert len(released) == 1

    # This is a fresh real Core owner, not a mocked release/constructor call.
    resumed = build_execution_context(
        FileSystemCAS(tmp_path), registry_ref, run_id=run_id, resume_run_dir=run_dir
    )
    assert resumed.run.run_manifest.started_at == initial.run.run_manifest.started_at
    resumed.run.suspend_for_resume()


def test_eval_safety_context_fields_are_keyword_only() -> None:
    """Safety transport cannot consume the last compatible positional memory slot."""
    signature = inspect.signature(ExecutionContext)
    assert signature.parameters["memory"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert (
        signature.parameters["eval_safety_execution_context"].kind is inspect.Parameter.KEYWORD_ONLY
    )
    assert signature.parameters["eval_safety_verifier"].kind is inspect.Parameter.KEYWORD_ONLY

    memory = object()
    safety_context = object()
    verifier = object()
    context = ExecutionContext(
        object(),
        object(),
        logging.getLogger("test.eval-safety-context"),
        None,
        None,
        None,
        0,
        None,
        None,
        None,
        None,
        memory,
        eval_safety_execution_context=safety_context,
        eval_safety_verifier=verifier,
    )

    assert context.memory is memory
    assert context.eval_safety_execution_context is safety_context
    assert context.eval_safety_verifier is verifier


def test_resolve_store_keeps_content_addressed_filesystem_cas_under_tenant_scope(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path)

    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        resolved = _resolve_store(store)
        ref = resolved.put_bytes(
            b"supplied tenant-a workflow artifact",
            PutOptions(kind="scientist.supplied_store_custody", media_type="text/plain"),
        )

    assert resolved is not store
    with tenant_scope(None, tenant_id="tenant-b", cell_id="cell-b"):
        with pytest.raises(ArtifactOwnershipError):
            resolved.get_bytes(ref.artifact_id)

    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        assert resolved.get_bytes(ref.artifact_id) == b"supplied tenant-a workflow artifact"


def test_resolve_store_normalizes_raw_filesystem_store_factory_under_tenant_scope(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path)

    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        resolved = _resolve_store(None, store_factory=lambda: store)
        ref = resolved.put_bytes(
            b"factory tenant-a workflow artifact",
            PutOptions(kind="scientist.factory_store_custody", media_type="text/plain"),
        )

    with tenant_scope(None, tenant_id="tenant-b", cell_id="cell-b"):
        with pytest.raises(ArtifactOwnershipError):
            resolved.get_bytes(ref.artifact_id)


def test_resolve_store_preserves_unscoped_supplied_filesystem_candidate(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)

    resolved = _resolve_store(store)
    ref = resolved.put_bytes(
        b"unscoped supplied candidate",
        PutOptions(kind="scientist.unscoped_candidate", media_type="text/plain"),
    )

    assert resolved is not store
    assert resolved.get_bytes(ref.artifact_id) == b"unscoped supplied candidate"


def test_resolve_store_unscoped_supplied_view_hides_existing_tenant_claims(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        tenant_store = _resolve_store(store)
        ref = tenant_store.put_bytes(
            b"supplied tenant-owned artifact",
            PutOptions(kind="scientist.supplied_tenant_claim", media_type="text/plain"),
        )

    unscoped_store = _resolve_store(store)
    with pytest.raises(ArtifactOwnershipError):
        unscoped_store.get_bytes(ref.artifact_id)


def test_resolve_store_preserves_strict_tenant_filesystem_view_identity(tmp_path) -> None:
    store = FileSystemCAS(tmp_path).for_tenant("tenant-a", "cell-a")

    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        resolved = _resolve_store(store)

    assert resolved is store


def test_resolve_store_normalizes_raw_filesystem_store_from_access_scope(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    access_scope = AccessScope(
        tenant_id="tenant-a",
        cell_id="cell-a",
        principal_type="user",
        user_sub="alice",
        roles=frozenset({PolicyOSRole.ADMIN}),
        max_pii_tier=PIIAccessLevel.NONE,
        mfa_verified=True,
    )

    token = set_current_access_scope(access_scope)
    try:
        resolved = _resolve_store(store)
        ref = resolved.put_bytes(
            b"access-scope workflow artifact",
            PutOptions(kind="scientist.access_scope_store_custody", media_type="text/plain"),
        )
    finally:
        reset_current_access_scope(token)

    with tenant_scope(None, tenant_id="tenant-b", cell_id="cell-b"):
        with pytest.raises(ArtifactOwnershipError):
            resolved.get_bytes(ref.artifact_id)


def test_resolve_store_refuses_guarded_filesystem_store_without_owner_enforcement(
    tmp_path,
) -> None:
    from polisyos.runtime.http.resilience import guard_runtime_cas

    guarded_store = guard_runtime_cas(FileSystemCAS(tmp_path))

    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        with pytest.raises(ArtifactOwnershipError, match="ownership enforcement"):
            _resolve_store(guarded_store)


def test_resolve_store_keeps_guarded_content_addressed_filesystem_cas_under_tenant_scope(
    tmp_path,
) -> None:
    from polisyos.runtime.http.resilience import guard_runtime_cas

    guarded_store = guard_runtime_cas(FileSystemCAS(tmp_path).with_ambient_ownership_enforcement())

    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        resolved = _resolve_store(guarded_store)

    assert resolved is guarded_store


def test_default_store_records_tenant_owner_and_blocks_foreign_reads(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    import polisyos.scientist.orchestration.workflows.builder as builder

    monkeypatch.setattr(builder, "DEFAULT_CAS_ROOT", tmp_path / "default-cas")

    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        store = _resolve_store(None)
        ref = store.put_bytes(
            b"tenant-a default workflow artifact",
            PutOptions(kind="scientist.default_store_custody", media_type="text/plain"),
        )

    with tenant_scope(None, tenant_id="tenant-b", cell_id="cell-b"):
        with pytest.raises(ArtifactOwnershipError):
            store.get_bytes(ref.artifact_id)

    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        assert store.get_bytes(ref.artifact_id) == b"tenant-a default workflow artifact"


def test_default_store_keeps_unscoped_candidate_io_usable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    import polisyos.scientist.orchestration.workflows.builder as builder

    monkeypatch.setattr(builder, "DEFAULT_CAS_ROOT", tmp_path / "default-cas")
    store = _resolve_store(None)
    ref = store.put_bytes(
        b"unscoped candidate artifact",
        PutOptions(kind="scientist.default_store_candidate", media_type="text/plain"),
    )

    assert store.get_bytes(ref.artifact_id) == b"unscoped candidate artifact"


def test_artifact_ref_or_none_assertion_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*args, **kwargs):
        del args, kwargs
        raise AssertionError("artifact-ref-broken")

    import polisyos.scientist.orchestration.workflows.builder as builder

    monkeypatch.setattr(builder.ArtifactRef, "model_validate", _boom)

    with pytest.raises(AssertionError, match="artifact-ref-broken"):
        _artifact_ref_or_none({"artifact_id": "broken"})


@pytest.mark.parametrize(
    "runner",
    [
        run_default_workflow,
        run_policy_design_workflow,
        run_discovery_workflow,
        run_policy_verified_workflow,
        run_causal_full_workflow,
    ],
)
def test_workflow_runners_use_branch_local_snapshot_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    runner,
    runner_context: ExecutionContext,
) -> None:
    store = FileSystemCAS(tmp_path)
    original_inputs = {INPUT_REGISTRY_BUNDLE_REF: _ref("1", "core.registry_bundle")}
    if runner is run_policy_verified_workflow:
        from tests.unit.scientist.policy_design.test_policy_verified_workflow_e2e import (
            _selected_fixture_trinity,
        )

        _snapshot, selected = _selected_fixture_trinity(store)
        original_inputs = {
            INPUT_REGISTRY_BUNDLE_REF: build_default_registry_bundle(
                store, return_selected_profile=True
            ).bundle_ref,
            INPUT_TRINITY_BUNDLE_REF: ArtifactRef.model_validate(selected.model_dump()),
        }
    state = ExperimentState(
        run_id="R_builder_snapshot",
        inputs=dict(original_inputs),
        params={"nested": {"value": "original"}},
    )
    execution_result = MagicMock(report=MagicMock(status="ok"))
    lock = SimpleNamespace(release=MagicMock())
    captured_state: dict[str, ExperimentState] = {}
    captured_safety: dict[str, object] = {}
    eval_safety_execution_context = object()
    eval_safety_verifier = object()

    import polisyos.scientist.orchestration.workflows.builder as builder

    class _Executor:
        def execute(self, workflow, branch_state):
            del workflow
            captured_state["value"] = branch_state
            branch_state.params["mutated"] = True
            branch_state.params["nested"]["value"] = "updated"
            branch_state.inputs["branch_only"] = _ref("2", "scientist.test")
            return execution_result

    def _build_execution_context(*args, **kwargs):
        del args
        captured_safety["execution_context"] = kwargs["eval_safety_execution_context"]
        captured_safety["verifier"] = kwargs["eval_safety_verifier"]
        return runner_context

    monkeypatch.setattr(builder, "_ensure_snapshot_bind", lambda _state: None)
    monkeypatch.setattr(builder, "acquire_run_lock", lambda *args, **kwargs: lock)
    monkeypatch.setattr(
        builder,
        "build_execution_context",
        _build_execution_context,
    )
    monkeypatch.setattr(builder, "build_registry_with_builtin_nodes", lambda: object())
    monkeypatch.setattr(builder, "CASCheckpointHook", lambda *args, **kwargs: object())
    monkeypatch.setattr(builder, "WorkflowExecutor", lambda *args, **kwargs: _Executor())
    monkeypatch.setattr(
        builder.WorkflowRunnerConfig,
        "from_env",
        staticmethod(lambda: SimpleNamespace(backend="local", max_parallelism=1)),
    )
    monkeypatch.setattr(builder, "default_workflow_spec", lambda: object())
    monkeypatch.setattr(builder, "policy_design_workflow_spec", lambda: object())
    monkeypatch.setattr(builder, "discovery_workflow_spec", lambda: object())
    monkeypatch.setattr(builder, "policy_verified_workflow_spec", lambda: object())
    monkeypatch.setattr(builder, "causal_full_workflow_spec", lambda: object())

    result = runner(
        state,
        store=store,
        foundry=object(),
        eval_safety_execution_context=eval_safety_execution_context,
        eval_safety_verifier=eval_safety_verifier,
    )

    assert result is execution_result
    assert captured_state["value"] is not state
    assert state.params == {"nested": {"value": "original"}}
    assert state.inputs == original_inputs
    assert captured_state["value"].params["nested"]["value"] == "updated"
    assert "branch_only" in captured_state["value"].inputs
    assert captured_safety["execution_context"] is eval_safety_execution_context
    assert captured_safety["verifier"] is eval_safety_verifier
    lock.release.assert_called_once_with()


def test_policy_workflow_requests_method_obligations_before_claim_drafting(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    runner_context: ExecutionContext,
) -> None:
    state = ExperimentState(
        run_id="R_policy_method_obligations",
        execution_profile="research",
        inputs={INPUT_REGISTRY_BUNDLE_REF: _ref("1", "core.registry_bundle")},
        params={
            "expected_method_expectations": [
                "distributional_evidence",
                "implementation_feasibility",
            ],
        },
    )
    store = FileSystemCAS(tmp_path)
    lock = SimpleNamespace(release=MagicMock())
    captured_state: dict[str, ExperimentState] = {}

    import polisyos.scientist.orchestration.workflows.builder as builder

    class _Executor:
        def execute(self, workflow, branch_state):
            del workflow
            captured_state["value"] = branch_state
            obligation_ref = branch_state.params["foundry_method_obligation_report_ref"]
            assert isinstance(obligation_ref, str)
            assert obligation_ref.startswith("sha256:")
            assert branch_state.params["foundry_method_obligations_requested_before_claims"] is True
            assert branch_state.params["foundry_method_obligation_report_status"] == "fail"
            assert branch_state.params[
                "foundry_method_obligation_expected_method_expectations"
            ] == [
                "distributional_evidence",
                "implementation_feasibility",
            ]
            assert branch_state.params["foundry_method_obligation_report_blocking_issue_count"] > 0
            assert (
                str(branch_state.reports_index["foundry_method_obligation_report"].artifact_id)
                == obligation_ref
            )
            return SimpleNamespace(report=MagicMock(status="ok"), state=branch_state)

    monkeypatch.setattr(builder, "_ensure_snapshot_bind", lambda _state: None)
    monkeypatch.setattr(builder, "acquire_run_lock", lambda *args, **kwargs: lock)
    monkeypatch.setattr(
        builder,
        "build_execution_context",
        lambda *args, **kwargs: runner_context,
    )
    monkeypatch.setattr(builder, "build_registry_with_builtin_nodes", lambda: object())
    monkeypatch.setattr(builder, "CASCheckpointHook", lambda *args, **kwargs: object())
    monkeypatch.setattr(builder, "WorkflowExecutor", lambda *args, **kwargs: _Executor())
    monkeypatch.setattr(builder, "policy_design_workflow_spec", lambda: object())

    result = run_policy_design_workflow(
        state,
        store=store,
        foundry=object(),
    )

    assert result.state is captured_state["value"]
    assert "foundry_method_report_ref" in result.state.params
    lock.release.assert_called_once_with()
