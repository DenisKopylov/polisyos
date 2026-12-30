from __future__ import annotations

import importlib
import json
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from polisyos.core.contracts.control import (
    LexTriggerRequest,
    NaturalLanguageRunRequest,
    PolicyFlags,
    WorkflowRunRequest,
)
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.execution_policy import RuntimePrincipal
from polisyos.runtime.http.resilience import GuardedDependencyProxy
from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
from tests._helpers.control_worker import dispatch_one_control_job
from tests._helpers.runtime_http import (
    _build_control_service,
    _DeterministicSpanSupportClient,
    _field_pilot_intake,
    _valid_intake_for_mode,
)
from tests.unit.runtime.http.control_service_test_support import (
    bound_nl_authorization_proof,
)
from tests.unit.runtime.http.test_control_service_di import _fixture_claims


@pytest.mark.parametrize("guarded", [False, True])
def test_scoped_json_writer_binds_each_profile_before_returning_it(
    tmp_path, monkeypatch, guarded: bool
) -> None:
    """Equal JSON for two owners must never make their selected views interchangeable."""
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.core.artifacts.manifest import ArtifactRef, ArtifactTenantContextInfo
    from polisyos.core.security.tenant_context import clear_tenant_context
    from polisyos.runtime.http.resilience import guard_runtime_cas

    root = tmp_path / "cas"
    backend = FileSystemCAS(root).with_ambient_ownership_enforcement()
    store = guard_runtime_cas(backend) if guarded else backend
    service = _build_control_service(tmp_path, artifact_store=store)

    def write(cell_id: str) -> ArtifactRef:
        return service._put_json_artifact_ref(
            {"evidence": "same bytes"},
            kind="runtime.control.owner_fixture",
            schema_name="polisyos.runtime.OwnerFixture",
            tenant_context=ArtifactTenantContextInfo(tenant_id="owner", cell_id=cell_id),
        )

    try:
        with clear_tenant_context():
            first, second = write("north"), write("south")
            assert first.artifact_id == second.artifact_id
            assert first.manifest_profile_sha256 != second.manifest_profile_sha256
            reader = FileSystemCAS(root)
            north = reader.for_tenant("owner", "north")
            south = reader.for_tenant("owner", "south")
            assert north.has(first) and not north.has(second)
            assert south.has(second) and not south.has(first)
            assert north.get_bytes(first) == south.get_bytes(second)
            assert not reader.for_tenant("other", "north").has(first)
            if guarded:

                def unavailable(operation: object) -> None:
                    raise RuntimeError("writer_guard_unavailable")

                with monkeypatch.context() as context:
                    context.setattr(store, "run_operation", unavailable)
                    with pytest.raises(RuntimeError, match="writer_guard_unavailable"):
                        write("denied")
                    assert not reader.for_tenant("owner", "denied").has(first.artifact_id)
            monkeypatch.setattr(backend, "for_tenant", None)
            with pytest.raises(RuntimeError, match="tenant_scoped_artifact_writer_unavailable"):
                write("unbound")
            assert not reader.for_tenant("owner", "unbound").has(first.artifact_id)
    finally:
        service.close()


def _create_legacy_workflow_job(
    service: ControlPlaneService,
    *,
    job_id: str,
    run_id: str,
    payload: dict[str, object],
) -> str:
    """Create a pre-scope workflow row with an old-format creation envelope."""
    from polisyos.core.security.tenant_context import clear_tenant_context

    with clear_tenant_context():
        payload_ref = service._persist_job_payload(  # noqa: SLF001
            job_kind="workflow_run",
            payload=payload,
        )
    policy_flags = PolicyFlags().model_dump(mode="json")
    service._control_store.create_job(  # noqa: SLF001
        job_id=job_id,
        kind="workflow_run",
        run_id=run_id,
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags=policy_flags,
        capability_manifest_ref=None,
        payload_ref=payload_ref,
        submitted_by="legacy-r14",
        creation_event_payload={
            "job_id": job_id,
            "run_id": run_id,
            "job_kind": "workflow_run",
            "pipeline_id": None,
            "payload_ref": payload_ref,
            "submitted_by": "legacy-r14",
            "requested_execution_profile": None,
            "effective_execution_profile": "dev",
            "policy_flags": policy_flags,
            "capability_manifest_ref": None,
            # Older rows have no typed scope. Payload fields cannot fill this gap.
        },
    )
    return payload_ref


def _bind_local_producer_settlement_store(service, tmp_path) -> None:
    """Bind the same durable producer owner used by served control jobs."""
    from polisyos.scientist.orchestration.engine.budget import BudgetState
    from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
    from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware

    service.bind_llm_producer_settlement_store(
        BudgetMiddleware(
            BudgetState(),
            ledger=FileBudgetLedger(tmp_path / "producer-ledger.json"),
        )
    )


def test_unknown_scope_payload_identity_is_cleared_before_transition_stub(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.core.security.access_scope import AccessScope
    from polisyos.core.security.tenant_context import (
        get_current_access_scope_or_none,
        get_current_cell_id,
        get_current_tenant_id_or_none,
        reset_current_access_scope,
        set_current_access_scope,
        tenant_scope,
    )

    service = _build_control_service(tmp_path)
    job_id = "job-r14-legacy-unclaimed-candidate"
    run_id = "run-r14-legacy-unclaimed-candidate"
    forged_identity = {
        "tenant_id": "tenant-poisoned-a",
        "cell_id": "cell-poisoned-a",
        "job_id": "job-payload-forged",
        "run_id": "run-payload-forged",
        "runtime_identity": {
            "tenant_id": "tenant-runtime-forged",
            "cell_id": "cell-runtime-forged",
            "job_id": "job-runtime-forged",
            "run_id": "run-runtime-forged",
        },
    }
    payload = {
        **forged_identity,
        "run_id": run_id,
        "state_payload": {
            "run_id": run_id,
            "inputs": {},
            **forged_identity,
            "params": dict(forged_identity),
        },
        "checkpoint_policy": None,
    }
    try:
        _create_legacy_workflow_job(
            service,
            job_id=job_id,
            run_id=run_id,
            payload=payload,
        )
        reads: list[tuple[str | None, str | None, object]] = []
        original_load = service._load_payload_ref  # noqa: SLF001

        def observe_scope_on_reads(ref: str, *, kind: str):
            reads.append(
                (
                    get_current_tenant_id_or_none(),
                    get_current_cell_id(),
                    get_current_access_scope_or_none(),
                )
            )
            return original_load(ref, kind=kind)

        monkeypatch.setattr(service, "_load_payload_ref", observe_scope_on_reads)
        transition_calls: list[dict[str, object]] = []

        def run_unclaimed_candidate(state_payload, _checkpoint_policy, **_kwargs):
            # This probe checks identity sanitization only; the served candidate
            # limitation and persisted readback are tested on the real workflow.
            transition_calls.append(dict(state_payload))
            return {"status": "transition_stub_completed"}

        monkeypatch.setattr(
            service,
            "_execute_workflow_control_transition",
            run_unclaimed_candidate,
        )
        monkeypatch.setattr(
            service,
            "_finalize_workspace_loop_run_proof",
            lambda **_kwargs: None,
        )
        poison = AccessScope.for_service(
            tenant_id="tenant-poisoned-a",
            cell_id="cell-poisoned-a",
            spiffe_id="spiffe://r14/unknown-scope-poison",
        )
        with tenant_scope(
            None,
            tenant_id="tenant-poisoned-a",
            cell_id="cell-poisoned-a",
        ):
            token = set_current_access_scope(poison)
            try:
                dispatch_one_control_job(
                    store=service._control_store,  # noqa: SLF001
                    handler=service._process_control_job,  # noqa: SLF001
                    expected_job_id=job_id,
                )
            finally:
                reset_current_access_scope(token)

        completed = service.get_job_status(job_id)
        assert completed.state == "completed"
        assert transition_calls
        sanitized = transition_calls[0]
        assert sanitized["job_id"] == job_id
        assert sanitized["run_id"] == run_id
        assert not {"tenant_id", "cell_id", "runtime_identity"}.intersection(sanitized)
        assert not {
            "tenant_id",
            "cell_id",
            "job_id",
            "run_id",
            "runtime_identity",
        }.intersection(sanitized["params"])
        assert reads
        assert all(
            tenant is None and cell is None and scope is None for tenant, cell, scope in reads
        )

        current = service._control_store.get_job(job_id)  # noqa: SLF001
        assert current is not None and current.capability_manifest_ref
        manifest = original_load(
            current.capability_manifest_ref, kind="runtime.capability_manifest"
        )
        actor = manifest["actor"]
        assert actor["subject"] == "anonymous"
        assert actor["authenticated"] is False
        assert actor["tenant_id"] is None
        assert actor["cell_id"] is None
        assert actor["roles"] == []
    finally:
        service.close()


def test_unknown_scope_cannot_use_matching_ambient_tenant_for_owned_payload(
    runtime_api_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.core.artifacts import ArtifactOwnershipError
    from polisyos.core.security.access_scope import AccessScope
    from polisyos.core.security.tenant_context import (
        get_current_access_scope_or_none,
        get_current_cell_id,
        get_current_tenant_id_or_none,
        reset_current_access_scope,
        set_current_access_scope,
        tenant_scope,
    )

    service = runtime_api_env["app"].state._control_service
    if service._worker is not None:
        service._worker.stop()
    control_routes = importlib.import_module("polisyos.runtime.http.routes.control")
    monkeypatch.setattr(control_routes, "_get_principal", lambda _request: RuntimePrincipal())
    # Keep the runtime-supplied GuardedDependencyProxy; unwrapping this method
    # returns its raw CAS and would bypass the executor/context boundary under test.
    guarded_store = service._artifact_store  # noqa: SLF001
    launch_body = {
        "data_source": {"data_snapshot_ref": runtime_api_env["root_artifact_id"]},
        "params": {
            "slice0_fixture_id": "ua_msme_credit_worldbank_measurement",
            "tenant_id": runtime_api_env["tenant_a"],
            "cell_id": runtime_api_env["cell_a"],
        },
    }
    missing_key = runtime_api_env["client"].post(
        "/api/v1/control/runs",
        json=launch_body,
    )
    assert missing_key.status_code == 422, missing_key.text
    assert missing_key.json()["code"] == "operation_intent_key_required"
    response = runtime_api_env["client"].post(
        "/api/v1/control/runs",
        headers={"Idempotency-Key": "unknown-scope-owner-candidate"},
        json=launch_body,
    )
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "workflow_launch_authorization_not_established"
    # Current route admission refuses this unbound principal. Exercise the
    # historical row at the worker boundary directly, where ambient scope must
    # never repair the missing persisted owner scope.
    job_id = "job-r14-legacy-unscoped-owned-payload"
    run_id = "run-r14-legacy-unscoped-owned-payload"
    _create_legacy_workflow_job(
        service,
        job_id=job_id,
        run_id=run_id,
        payload={
            "run_id": run_id,
            "state_payload": {"run_id": run_id, "inputs": {}, "params": {}},
            "checkpoint_policy": None,
        },
    )
    job = service._control_store.get_job(job_id)  # noqa: SLF001
    assert job is not None and job.payload_ref is not None
    try:
        guarded_store.record_artifact_owner(
            job.payload_ref,
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=runtime_api_env["cell_a"],
            writer="test_unknown_scope_cannot_use_matching_ambient_tenant_for_owned_payload",
        )
        reads: list[tuple[str, str | None, str | None, object]] = []
        ownership_errors: list[ArtifactOwnershipError] = []
        original_load = service._load_payload_ref  # noqa: SLF001

        def observe_scope_before_read(ref: str, *, kind: str):
            reads.append(
                (
                    ref,
                    get_current_tenant_id_or_none(),
                    get_current_cell_id(),
                    get_current_access_scope_or_none(),
                )
            )
            try:
                return original_load(ref, kind=kind)
            except ArtifactOwnershipError as error:
                ownership_errors.append(error)
                raise

        monkeypatch.setattr(service, "_load_payload_ref", observe_scope_before_read)
        refresh_calls: list[str] = []

        def observe_refresh(**kwargs):
            refresh_calls.append(kwargs["job"].job_id)
            raise AssertionError("payload denial must precede manifest refresh")

        monkeypatch.setattr(service, "_refresh_capability_manifest", observe_refresh)
        transition_calls: list[bool] = []
        monkeypatch.setattr(
            service,
            "_execute_workflow_control_transition",
            lambda *_args, **_kwargs: transition_calls.append(True),
        )
        poison = AccessScope.for_service(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=runtime_api_env["cell_a"],
            spiffe_id="spiffe://r14/unknown-owner-negative",
        )
        with tenant_scope(
            None,
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=runtime_api_env["cell_a"],
        ):
            token = set_current_access_scope(poison)
            try:
                assert get_current_tenant_id_or_none() == runtime_api_env["tenant_a"]
                assert get_current_cell_id() == runtime_api_env["cell_a"]
                assert get_current_access_scope_or_none() == poison
                dispatch_one_control_job(
                    store=service._control_store,  # noqa: SLF001
                    handler=service._process_control_job,  # noqa: SLF001
                    expected_job_id=job_id,
                )
            finally:
                reset_current_access_scope(token)

        failed = service.get_job_status(job_id)
        assert failed.state == "failed"
        assert transition_calls == []
        assert refresh_calls == []
        assert reads == [(job.payload_ref, None, None, None)]
        assert len(ownership_errors) == 1
    finally:
        if service._worker is not None:
            service._worker.stop()


def test_capability_manifest_binding_is_type_strict_and_role_exact(tmp_path) -> None:
    service = _build_control_service(tmp_path)
    principal = RuntimePrincipal(
        subject="user-fixture",
        tenant_id="tenant-fixture",
        cell_id="cell-fixture",
        roles=frozenset({"analyst", "researcher"}),
        authenticated=True,
    )
    try:
        launch = service.launch_workflow_run(
            WorkflowRunRequest(data_source={"data_snapshot_ref": "sha256:" + "a" * 64}),
            principal=principal,
        )
        job = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert job is not None and job.capability_manifest_ref is not None
        manifest = service._load_payload_ref(
            job.capability_manifest_ref, kind="runtime.capability_manifest"
        )  # noqa: SLF001
        policy = service._resolve_execution_policy(  # noqa: SLF001
            requested_profile=job.requested_execution_profile,
            policy_flags=PolicyFlags.model_validate(job.policy_flags),
            principal=principal,
        )
        execution_scope = service._execution_scope_for_policy(policy)  # noqa: SLF001

        def reverse_object_keys(value):
            if isinstance(value, dict):
                return {key: reverse_object_keys(value[key]) for key in reversed(tuple(value))}
            if isinstance(value, list):
                return [reverse_object_keys(item) for item in value]
            return value

        reordered_ref = service._put_json_artifact(  # noqa: SLF001
            reverse_object_keys(manifest),
            kind="runtime.capability_manifest",
            schema_name="polisyos.runtime.CapabilityManifest",
        )
        assert (
            service._validate_capability_manifest_for_scope(  # noqa: SLF001
                manifest_ref=reordered_ref,
                job=job,
                execution_scope=execution_scope,
            )["actor"]
            == manifest["actor"]
        )

        boolean_key = next(
            key for key, value in manifest["policy_flags"].items() if type(value) is bool
        )
        malformed_manifests = []
        malformed_policy = deepcopy(manifest)
        malformed_policy["policy_flags"][boolean_key] = int(
            malformed_policy["policy_flags"][boolean_key]
        )
        malformed_manifests.append(
            (malformed_policy, "control_job_capability_manifest_binding_mismatch")
        )

        malformed_roles = deepcopy(manifest)
        roles = malformed_roles["actor"]["roles"]
        malformed_roles["actor"]["roles"] = [*roles, *roles]
        malformed_manifests.append(
            (malformed_roles, "control_job_capability_manifest_actor_mismatch")
        )

        reordered_roles = deepcopy(manifest)
        reordered_roles["actor"]["roles"] = list(reversed(roles))
        malformed_manifests.append(
            (reordered_roles, "control_job_capability_manifest_actor_mismatch")
        )

        malformed_role_type = deepcopy(manifest)
        malformed_role_type["actor"]["roles"] = [
            *malformed_role_type["actor"]["roles"],
            False,
        ]
        malformed_manifests.append(
            (malformed_role_type, "control_job_capability_manifest_actor_mismatch")
        )

        for malformed, expected_error in malformed_manifests:
            malformed_ref = service._put_json_artifact(  # noqa: SLF001
                malformed,
                kind="runtime.capability_manifest",
                schema_name="polisyos.runtime.CapabilityManifest",
            )
            with pytest.raises(RuntimeError, match=expected_error):
                service._validate_capability_manifest_for_scope(  # noqa: SLF001
                    manifest_ref=malformed_ref,
                    job=job,
                    execution_scope=execution_scope,
                )
    finally:
        service.close()


def test_execution_scope_issuer_rejects_malformed_identity_without_normalizing(
    tmp_path,
) -> None:
    service = _build_control_service(tmp_path)
    principal = RuntimePrincipal(
        subject="user-fixture",
        tenant_id="tenant-fixture",
        cell_id="cell-fixture",
        roles=frozenset({"analyst", "researcher"}),
        authenticated=True,
    )
    try:
        policy = service._resolve_execution_policy(  # noqa: SLF001
            requested_profile="dev",
            policy_flags=PolicyFlags(),
            principal=principal,
        )
        canonical_scope = service._execution_scope_for_policy(policy)  # noqa: SLF001
        assert canonical_scope.status == "established"
        assert canonical_scope.actor_roles == ("analyst", "researcher")

        malformed_actors = [
            (
                "padded_role",
                {**policy.actor, "roles": [" admin "]},
            ),
            (
                "duplicate_roles",
                {**policy.actor, "roles": ["analyst", "analyst"]},
            ),
            (
                "nonstr_role",
                {**policy.actor, "roles": ["analyst", False]},
            ),
            (
                "unsorted_roles",
                {**policy.actor, "roles": ["researcher", "analyst"]},
            ),
            (
                "padded_subject",
                {**policy.actor, "subject": " user-fixture"},
            ),
            (
                "padded_tenant",
                {**policy.actor, "tenant_id": " tenant-fixture"},
            ),
            (
                "padded_cell",
                {**policy.actor, "cell_id": "cell-fixture "},
            ),
        ]
        for case, actor in malformed_actors:
            scope = service._execution_scope_for_policy(  # noqa: SLF001
                replace(policy, actor=actor)
            )
            assert scope.status == "not_established", case
            assert scope.tenant_id is None, case
            assert scope.cell_id is None, case
            assert scope.actor_subject is None, case
            assert scope.actor_authenticated is False, case
            assert scope.actor_roles == (), case
    finally:
        service.close()


def test_lex_worker_keeps_completion_diagnostic_under_admitted_scope(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import polisyos.runtime.http.services.control.job_diagnostics as job_diagnostics

    service = _build_control_service(tmp_path)
    diagnostic_logs: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        job_diagnostics.logger,
        "debug",
        lambda *args, **_kwargs: diagnostic_logs.append(args),
    )

    async def completed_pipeline(_config: object) -> None:
        return None

    monkeypatch.setattr(
        "polisyos.data_forge.read_api.legal.run_batch_pipeline",
        completed_pipeline,
    )
    try:
        launch = service.trigger_lex_pipeline(
            LexTriggerRequest(
                cards_path=str(tmp_path / "cards.json"),
                texts_path=str(tmp_path / "texts"),
                output_dir=str(tmp_path / "lex-output"),
                stages={
                    "parse": True,
                    "structure": False,
                    "spo": False,
                    "graph": False,
                    "embed": False,
                },
            ),
            principal=RuntimePrincipal.from_user_claims(_fixture_claims()),
            idempotency_key="lex-worker-diagnostic-idempotency-01",
            actor_principal_type="user",
        )
        admission_events = service._control_store.list_diagnostic_events(  # noqa: SLF001
            job_id=launch.job_id
        )
        assert [event.event.phase for event in admission_events] == [
            "job_admission",
            "job_admission",
            "job_admission",
        ]
        admitted_job = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert admitted_job is not None
        created_source = service._control_store._get_job_created_source_event_record(  # noqa: SLF001
            launch.job_id
        )
        from polisyos.runtime.http.services.control_plane_store import (
            _control_job_execution_scope_from_event,
        )

        created_payload = service._control_store.get_job_created_event_payload(  # noqa: SLF001
            launch.job_id
        )
        admission_scope = _control_job_execution_scope_from_event(created_payload)
        false_admission_attempt = service._emit_runtime_diagnostic_event(  # noqa: SLF001
            execution_scope=admission_scope,
            job_id=launch.job_id,
            run_id=admitted_job.run_id,
            execution_profile=admitted_job.effective_execution_profile,
            phase="job_admission",
            event_type="polisyos.runtime.diagnostic.phase_transition.v1",
            event_payload={"attempt": 1},
        )
        assert false_admission_attempt.status == "not_persisted"
        from pydantic import ValidationError

        from polisyos.core.security.tenant_context import tenant_scope
        from polisyos.runtime.http.services.control.job_diagnostics import (
            _ControlJobExecutionBinding,
        )

        assert [event.event.event_type for event in admission_events] == [
            "polisyos.runtime.diagnostic.cas_write.v1",
            "polisyos.runtime.diagnostic.cas_write.v1",
            "polisyos.runtime.diagnostic.phase_transition.v1",
        ]
        assert admission_scope.status == "established"
        for event in admission_events:
            if event.event.event_type == "polisyos.runtime.diagnostic.cas_write.v1":
                assert event.payload_ref is not None and event.payload_inline is None
                assert event.payload_ref == event.payload_sha256
            else:
                assert event.payload_inline is not None and event.payload_ref is None
            with tenant_scope(
                None,
                tenant_id=admission_scope.tenant_id,
                cell_id=admission_scope.cell_id,
            ):
                payload = service._diagnostic_event_log.load_payload(event)  # noqa: SLF001
            assert payload is not None
            binding = payload["control_job_execution_binding"]
            assert binding["schema_version"] == (
                "polisyos.runtime.control_job_admission_binding.v2"
            )
            assert binding["proof_phase"] == "job_admission"
            assert binding["binding_status"] == "creation_basis"
            assert binding["authority_role"] == "diagnostic_only"
            assert binding["control_job_id"] == launch.job_id
            assert binding["control_run_id"] == admitted_job.run_id
            assert binding["source_event_job_state"] == "pending"
            assert binding["source_event_type"] == "job_created"
            assert "source_event_id" not in binding
            assert "source_event_created_at" not in binding
            assert binding["source_event_payload_sha256"] == created_source.payload_sha256
            actual_source = service._control_store.get_job_admission_diagnostic_source_event_record(  # noqa: SLF001
                event_id=event.event.event_id, payload=payload
            )
            assert actual_source == created_source
            assert actual_source.event_id > 0 and actual_source.created_at.tzinfo is not None
            with pytest.raises(ValidationError):
                _ControlJobExecutionBinding.model_validate_json(json.dumps(binding))
            assert binding["bound_job_record_refs"] == [
                ref
                for ref in (admitted_job.payload_ref, admitted_job.capability_manifest_ref)
                if ref is not None
            ]
        dispatch_one_control_job(
            store=service._control_store,  # noqa: SLF001
            handler=service._process_control_job,  # noqa: SLF001
            expected_job_id=launch.job_id,
        )

        job = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert job is not None and job.state == "completed"
        records = service._control_store.list_diagnostic_events(  # noqa: SLF001
            job_id=launch.job_id
        )
        event = next(
            (
                record
                for record in records
                if record.event.phase == "lex_pipeline" and record.event.state_after == "completed"
            ),
            None,
        )
        assert event is not None, (
            f"completed diagnostic missing; persisted_events={records!r}; "
            f"diagnostic_logs={diagnostic_logs!r}"
        )
        assert event.event.tenant_id == _fixture_claims().tenant_id
        assert event.event.cell_id == _fixture_claims().cell_id
        assert event.payload_inline is not None
        assert event.payload_inline["execution_scope"]["status"] == "established"
        assert event.payload_inline["execution_scope"]["source"] == "job_admission"
        completed_binding = event.payload_inline["control_job_execution_binding"]
        assert completed_binding["proof_phase"] == "completed"
        assert completed_binding["source_event_job_state"] == "completed"
        assert completed_binding["control_job_id"] == launch.job_id
        assert completed_binding["control_worker_id"]
        assert completed_binding["control_worker_attempt"] == job.attempt
        assert completed_binding["source_event_type"] == "job_completed"
        assert completed_binding["source_event_id"] > 0
        assert completed_binding["source_event_created_at"]
        assert completed_binding["source_event_payload_sha256"].startswith("sha256:")
        start_event = next(
            record
            for record in records
            if record.event.phase == "job_execution"
            and record.event.event_type == "polisyos.runtime.diagnostic.producer_execution.v1"
        )
        assert start_event.payload_inline is not None
        running_binding = start_event.payload_inline["control_job_execution_binding"]
        assert running_binding["proof_phase"] == "running"
        assert running_binding["source_event_job_state"] == "running"
        assert running_binding["control_job_id"] == launch.job_id
        assert running_binding["control_worker_id"]
        assert running_binding["control_worker_attempt"] == job.attempt
        assert running_binding["source_event_type"] == "job_running"
        assert running_binding["source_event_id"] > 0
        assert running_binding["source_event_created_at"]
        assert running_binding["source_event_payload_sha256"].startswith("sha256:")
    finally:
        service.close()


@pytest.mark.parametrize("terminal_state", ["completed", "failed"])
def test_terminal_handler_diagnostic_rejects_foreign_and_replaced_attempt(
    tmp_path,
    terminal_state: str,
) -> None:
    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore

    service = _build_control_service(tmp_path)
    store = service._control_store  # noqa: SLF001
    scope_payload = {
        "schema_version": "polisyos.runtime.control_execution_scope.v1",
        "status": "established",
        "tenant_id": "tenant-diagnostic-owner",
        "cell_id": "cell-diagnostic-owner",
        "actor_subject": "diagnostic-owner",
        "actor_authenticated": True,
        "actor_roles": ["analyst"],
    }
    job_id = f"job-diagnostic-{terminal_state}-proof"
    run_id = f"run-diagnostic-{terminal_state}-proof"
    admin_store = None
    try:
        store.create_job(
            job_id=job_id,
            kind="workflow_run",
            run_id=run_id,
            pipeline_id=None,
            requested_execution_profile=None,
            effective_execution_profile="dev",
            policy_flags={},
            capability_manifest_ref="sha256:manifest-diagnostic",
            payload_ref="sha256:payload-diagnostic",
            submitted_by="diagnostic-owner",
            creation_event_payload={
                "job_id": job_id,
                "run_id": run_id,
                "job_kind": "workflow_run",
                "pipeline_id": None,
                "payload_ref": "sha256:payload-diagnostic",
                "submitted_by": "diagnostic-owner",
                "requested_execution_profile": None,
                "effective_execution_profile": "dev",
                "policy_flags": {},
                "capability_manifest_ref": "sha256:manifest-diagnostic",
                "execution_scope": scope_payload,
            },
        )
        leased = store.lease_next_job(worker_id="diagnostic-proof-worker", lease_seconds=60)
        assert leased is not None and leased.job_id == job_id
        with store.job_execution_fence(
            job_id=job_id,
            worker_id="diagnostic-proof-worker",
            attempt=leased.attempt,
        ):
            admission = store.current_execution_job_admission()
            assert admission.scope.tenant_id == scope_payload["tenant_id"]
            assert admission.scope.cell_id == scope_payload["cell_id"]
            if terminal_state == "completed":
                store.complete_job(
                    job_id=job_id,
                    progress={"phase": "completed"},
                )
            else:
                store.fail_job(
                    job_id=job_id,
                    error_message="controlled worker failure",
                    progress={"phase": "failed"},
                )
            event_args = {
                "execution_scope": admission.scope,
                "job_id": job_id,
                "run_id": run_id,
                "execution_profile": "dev",
                "phase": "worker_terminal",
                "event_type": "polisyos.runtime.diagnostic.phase_transition.v1",
                "state_before": "running",
                "state_after": terminal_state,
                "payload": {},
                "event_payload": {},
            }
            raw_store = store._target  # noqa: SLF001
            admin_store = ControlPlaneStore(
                backend="sqlite",
                sqlite_path=raw_store._sqlite_path,  # noqa: SLF001
            )
            terminal_event_type = f"job_{terminal_state}"
            terminal_row = raw_store._fetchone(  # noqa: SLF001
                "SELECT payload_json FROM control_job_events "
                "WHERE job_id = ? AND event_type = ? ORDER BY event_id DESC LIMIT 1",
                (job_id, terminal_event_type),
            )
            assert terminal_row is not None
            terminal_payload_json = terminal_row[0]
            admin_store._execute(  # noqa: SLF001
                "UPDATE control_job_events SET payload_json = ? "
                "WHERE job_id = ? AND event_type = ?",
                ("{", job_id, terminal_event_type),
            )
            malformed_source = service._emit_runtime_diagnostic_event(  # noqa: SLF001
                **event_args
            )
            assert malformed_source.status == "not_persisted"
            assert store.list_diagnostic_events(job_id=job_id) == []
            admin_store._execute(  # noqa: SLF001
                "UPDATE control_job_events SET payload_json = ? "
                "WHERE job_id = ? AND event_type = ?",
                (terminal_payload_json, job_id, terminal_event_type),
            )

            foreign_scope = replace(
                admission.scope,
                tenant_id="tenant-diagnostic-foreign",
            )
            misbound_scope = service._emit_runtime_diagnostic_event(  # noqa: SLF001
                **{**event_args, "execution_scope": foreign_scope}
            )
            assert misbound_scope.status == "not_persisted"

            for invalid_attempt in (100, True, "1", None):
                wrong_attempt = service._emit_runtime_diagnostic_event(  # noqa: SLF001
                    **{**event_args, "event_payload": {"attempt": invalid_attempt}}
                )
                assert wrong_attempt.status == "not_persisted"
            forged_binding = service._emit_runtime_diagnostic_event(  # noqa: SLF001
                **{
                    **event_args,
                    "event_payload": {
                        "control_job_execution_binding": {
                            "schema_version": ("polisyos.runtime.control_job_execution_binding.v1"),
                            "control_worker_attempt": leased.attempt,
                        }
                    },
                }
            )
            assert forged_binding.status == "not_persisted"

            accepted = service._emit_runtime_diagnostic_event(**event_args)  # noqa: SLF001
            assert accepted.status == "persisted"
            accepted_with_attempt = service._emit_runtime_diagnostic_event(  # noqa: SLF001
                **{**event_args, "event_payload": {"attempt": leased.attempt}}
            )
            assert accepted_with_attempt.status == "persisted"

            foreign = service._emit_runtime_diagnostic_event(  # noqa: SLF001
                **{**event_args, "job_id": "job-diagnostic-foreign"}
            )
            assert foreign.status == "not_persisted"

            # A completed/failed job cannot be revived as another attempt.
            # The supported expired-running takeover is exercised separately.
            from polisyos.runtime.http.services.control_plane_store import (
                ControlJobLeaseLostError,
            )

            with pytest.raises(ControlJobLeaseLostError):
                admin_store.mark_running(
                    job_id=job_id,
                    worker_id="replacement-diagnostic-worker",
                    lease_seconds=60,
                )
            retained = admin_store.get_job(job_id)
            assert retained is not None and retained.state == terminal_state
            assert retained.attempt == leased.attempt

        events = store.list_diagnostic_events(job_id=job_id)
        assert len(events) == 2
        for event in events:
            assert event.event.event_type == "polisyos.runtime.diagnostic.phase_transition.v1"
            assert event.event.tenant_id == scope_payload["tenant_id"]
            assert event.event.cell_id == scope_payload["cell_id"]
            assert event.payload_inline is not None
            binding = event.payload_inline["control_job_execution_binding"]
            assert binding["schema_version"] == (
                "polisyos.runtime.control_job_execution_binding.v1"
            )
            assert binding["proof_phase"] == terminal_state
            assert binding["control_job_id"] == job_id
            assert binding["control_run_id"] == run_id
            assert binding["control_worker_id"] == "diagnostic-proof-worker"
            assert binding["control_worker_attempt"] == leased.attempt
            assert binding["source_event_type"] == f"job_{terminal_state}"
            assert binding["source_event_id"] > 0
            assert binding["source_event_created_at"]
            assert binding["source_event_payload_sha256"].startswith("sha256:")
            assert binding["bound_job_record_refs"] == [
                "sha256:payload-diagnostic",
                "sha256:manifest-diagnostic",
            ]
            source_event = raw_store._latest_control_job_lifecycle_event_record(  # noqa: SLF001
                job_id=job_id,
                event_type=f"job_{terminal_state}",
            )
            assert binding["source_event_id"] == source_event.event_id
            assert binding[
                "source_event_created_at"
            ] == source_event.created_at.isoformat().replace("+00:00", "Z")
            assert binding["source_event_payload_sha256"] == source_event.payload_sha256
    finally:
        if admin_store is not None:
            admin_store.close()
        service.close()


@pytest.mark.parametrize("terminal_state", ["completed", "failed"])
def test_terminal_diagnostic_rejects_old_attempt_after_expired_running_takeover(
    tmp_path, monkeypatch: pytest.MonkeyPatch, terminal_state: str
) -> None:
    """Replace a still-running expired attempt, never resurrect a terminal row."""
    from polisyos.runtime.http.services import control_plane_store as store_module

    service = _build_control_service(tmp_path)
    store = service._control_store  # noqa: SLF001
    raw = store._target  # noqa: SLF001
    admin = store_module.ControlPlaneStore(
        backend="sqlite",
        sqlite_path=raw._sqlite_path,  # noqa: SLF001
    )
    job_id = f"expired-diagnostic-{terminal_state}"
    run_id = f"run-{job_id}"
    scope_payload = {
        "schema_version": "polisyos.runtime.control_execution_scope.v1",
        "status": "established",
        "tenant_id": "tenant-diagnostic-owner",
        "cell_id": "cell-diagnostic-owner",
        "actor_subject": "diagnostic-owner",
        "actor_authenticated": True,
        "actor_roles": ["analyst"],
    }
    try:
        store.create_job(
            job_id=job_id,
            kind="workflow_run",
            run_id=run_id,
            pipeline_id=None,
            requested_execution_profile=None,
            effective_execution_profile="dev",
            policy_flags={},
            capability_manifest_ref="sha256:manifest-diagnostic",
            payload_ref="sha256:payload-diagnostic",
            submitted_by="diagnostic-owner",
            creation_event_payload={
                "job_id": job_id,
                "run_id": run_id,
                "job_kind": "workflow_run",
                "pipeline_id": None,
                "payload_ref": "sha256:payload-diagnostic",
                "submitted_by": "diagnostic-owner",
                "requested_execution_profile": None,
                "effective_execution_profile": "dev",
                "policy_flags": {},
                "capability_manifest_ref": "sha256:manifest-diagnostic",
                "execution_scope": scope_payload,
            },
        )
        leased = store.lease_next_job(worker_id="old-diagnostic-worker", lease_seconds=60)
        assert leased is not None and leased.lease_expires_at is not None
        with store.job_execution_fence(
            job_id=job_id, worker_id="old-diagnostic-worker", attempt=leased.attempt
        ):
            original = store.current_execution_job_admission()
            takeover_at = leased.lease_expires_at + timedelta(seconds=1)
            monkeypatch.setattr(store_module, "_utc_now", lambda: takeover_at)
            admin.mark_running(job_id=job_id, worker_id="new-diagnostic-worker", lease_seconds=60)
            replacement = admin.get_job(job_id)
            assert replacement is not None and replacement.attempt == leased.attempt + 1
            with admin.job_execution_fence(
                job_id=job_id, worker_id="new-diagnostic-worker", attempt=replacement.attempt
            ):
                if terminal_state == "completed":
                    admin.complete_job(job_id=job_id, progress={"state": "completed"})
                else:
                    admin.fail_job(
                        job_id=job_id,
                        progress={"state": "failed"},
                        error_message="controlled replacement failure",
                    )
            rejected = service._emit_runtime_diagnostic_event(  # noqa: SLF001
                execution_scope=original.scope,
                job_id=job_id,
                run_id=run_id,
                execution_profile="dev",
                phase="worker_terminal",
                event_type="polisyos.runtime.diagnostic.phase_transition.v1",
                state_before="running",
                state_after=terminal_state,
                payload={},
                event_payload={"attempt": leased.attempt},
            )
            assert rejected.status == "not_persisted"
        retained = admin.get_job(job_id)
        assert retained is not None and retained.state == terminal_state
        assert retained.attempt == replacement.attempt
        assert store.list_diagnostic_events(job_id=job_id) == []
    finally:
        admin.close()
        service.close()


def test_approval_hook_persists_typed_limitation_when_request_scope_is_incomplete(
    tmp_path,
) -> None:
    from polisyos.core.security.access_scope import AccessScope
    from polisyos.core.security.tenant_context import tenant_scope

    service = _build_control_service(tmp_path)
    run_id = "run-r14-approval-diagnostic-scope"
    job_id = "job-r14-approval-diagnostic-scope"
    try:
        service._control_store.create_job(  # noqa: SLF001
            job_id=job_id,
            kind="workflow_run",
            run_id=run_id,
            pipeline_id=None,
            requested_execution_profile="dev",
            effective_execution_profile="dev",
            policy_flags={},
            capability_manifest_ref=None,
            payload_ref=None,
            submitted_by="test-approval-projection",
        )
        service._control_store.complete_job(  # noqa: SLF001
            job_id=job_id,
            run_id=run_id,
            progress={"state": "completed"},
        )
        incomplete_scope = AccessScope.for_service(
            tenant_id="tenant-request-owner",
            cell_id=None,
            spiffe_id="spiffe://r14/approval-hook",
        )
        with tenant_scope(
            None,
            tenant_id="tenant-request-owner",
            cell_id="cell-ambient-poison",
        ):
            service.record_production_approval_packet(
                run_id=run_id,
                approval_packet_ref="sha256:" + "f" * 64,
                decision="approved",
                request_access_scope=incomplete_scope,
            )

        event = next(
            record
            for record in service._control_store.list_diagnostic_events(  # noqa: SLF001
                job_id=job_id
            )
            if record.event.event_type == "polisyos.runtime.diagnostic.scope_limited.v1"
        )
        assert event.event.tenant_id == "tenant-unknown"
        assert event.event.cell_id == "cell-unknown"
        assert event.event.state_after == "not_established"
        assert event.payload_ref is None
        assert event.event.payload_ref is None
        assert event.event.artifact_refs == ()
        assert event.event.input_refs == ()
        assert event.payload_inline == {
            "execution_scope": {
                "schema_version": "polisyos.runtime.control_execution_scope.v1",
                "status": "not_established",
                "source": "authenticated_request",
                "limitation_code": "control_job_execution_scope_not_established",
            },
            "withheld_event_type": "polisyos.runtime.diagnostic.approval_decision.v1",
            "authority_status": "withheld",
            "limitation_code": "control_job_execution_scope_not_established",
        }
    finally:
        service.close()


def test_approval_hook_emits_event_from_verified_request_scope(tmp_path) -> None:
    from polisyos.core.security.access_scope import AccessScope
    from polisyos.core.security.tenant_context import tenant_scope

    service = _build_control_service(tmp_path)
    run_id = "run-r14-approval-diagnostic-established"
    job_id = "job-r14-approval-diagnostic-established"
    tenant_id = "tenant-request-owner"
    cell_id = "cell-request-owner"
    try:
        service._control_store.create_job(  # noqa: SLF001
            job_id=job_id,
            kind="workflow_run",
            run_id=run_id,
            pipeline_id=None,
            requested_execution_profile="dev",
            effective_execution_profile="dev",
            policy_flags={},
            capability_manifest_ref=None,
            payload_ref=None,
            submitted_by="test-approval-projection",
        )
        service._control_store.complete_job(  # noqa: SLF001
            job_id=job_id,
            run_id=run_id,
            progress={"state": "completed"},
        )
        request_scope = AccessScope.for_service(
            tenant_id=tenant_id,
            cell_id=cell_id,
            spiffe_id="spiffe://r14/approval-hook",
        )
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            service.record_production_approval_packet(
                run_id=run_id,
                approval_packet_ref="sha256:" + "e" * 64,
                decision="approved",
                request_access_scope=request_scope,
            )

        event = next(
            record
            for record in service._control_store.list_diagnostic_events(  # noqa: SLF001
                job_id=job_id
            )
            if record.event.event_type == "polisyos.runtime.diagnostic.approval_decision.v1"
        )
        assert event.event.tenant_id == tenant_id
        assert event.event.cell_id == cell_id
        assert event.event.state_after == "approved"
        assert event.payload_ref is not None
    finally:
        service.close()


def test_unknown_scope_acquisition_refuses_before_route_owner_or_effect_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from polisyos.runtime.http.services.acquisition_action_service import (
        AcquisitionActionService,
        AcquisitionActionServiceError,
    )
    from polisyos.runtime.http.services.control_plane_store import ControlJobExecutionScope

    service = object.__new__(AcquisitionActionService)
    calls: list[str] = []
    service._execution_port = object()
    monkeypatch.setattr(
        service,
        "_validated_mutation",
        lambda **_kwargs: calls.append("owner-resolution"),
        raising=False,
    )
    unknown_scope = ControlJobExecutionScope(
        status="not_established",
        tenant_id=None,
        cell_id=None,
        actor_subject=None,
        actor_authenticated=False,
        actor_roles=(),
    )

    with pytest.raises(
        AcquisitionActionServiceError,
        match="acquisition_job_owner_scope_not_established",
    ):
        service.handle_job(
            SimpleNamespace(kind="acquisition", run_id="run-r14-unknown-acquisition"),
            {
                "tenant_id": "tenant-poisoned-a",
                "cell_id": "cell-poisoned-a",
                "route_id": "sha256:" + "a" * 64,
                "request": {},
            },
            unknown_scope,
        )

    assert calls == []


def _job_created_event(service, job_id: str) -> tuple[int, dict[str, object]]:
    with service._control_store._sqlite_connection() as connection:  # noqa: SLF001
        rows = connection.execute(
            "SELECT event_id, payload_json FROM control_job_events "
            "WHERE job_id = ? AND event_type = 'job_created' ORDER BY event_id",
            (job_id,),
        ).fetchall()
    assert len(rows) == 1
    return int(rows[0][0]), json.loads(str(rows[0][1]))


def _outbox_payload(service, job_id: str) -> dict[str, object]:
    record = service._control_store.get_job_created_outbox_event(job_id)  # noqa: SLF001
    assert record is not None
    return dict(record.payload)


@pytest.mark.asyncio
async def test_plain_nl_job_persists_candidate_intent_and_reaches_candidate_compiler(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _build_control_service(tmp_path)
    _bind_local_producer_settlement_store(service, tmp_path)
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    try:
        request = NaturalLanguageRunRequest(
            request="Explore a policy option as a candidate.",
            llm_model="simulated-qwen",
            run_budget_usd=2.0,
            per_model_budget_usd=1.0,
            execution_plan={
                "stop_criteria": {"min_delta_improvement": 0.01},
            },
        )
        launch = await service.launch_nl_run(
            request,
            principal=RuntimePrincipal.from_user_claims(_fixture_claims()),
            authorization_proof=bound_nl_authorization_proof(_fixture_claims(), request),
            idempotency_key="candidate-intent-persistence",
        )
        record = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert record is not None
        status = service.get_job_status(launch.job_id)
        assert record.state == status.state == "pending"
        assert record.progress["state"] == status.progress["state"] == "pending"
        assert service._control_store.list_job_state_transitions(launch.job_id) == [  # noqa: SLF001
            "pending"
        ]
        created_event = service._control_store.get_job_created_event_payload(  # noqa: SLF001
            launch.job_id
        )
        assert created_event["state"] == "pending"
        outbox_payload = _outbox_payload(service, launch.job_id)
        assert outbox_payload["state"] == "pending"
        pending_admission_transitions = [
            item.event
            for item in service._control_store.list_diagnostic_events(  # noqa: SLF001
                job_id=launch.job_id
            )
            if item.event.event_type == "polisyos.runtime.diagnostic.phase_transition.v1"
        ]
        assert len(pending_admission_transitions) == 1
        assert pending_admission_transitions[0].state_after == "pending"
        payload = service._load_payload_ref(
            str(record.payload_ref), kind="runtime.control_job_payload.natural_language_run"
        )  # noqa: SLF001
        _, created_event = _job_created_event(service, launch.job_id)

        binding = payload.get("execution_intent_binding")
        assert isinstance(binding, dict)
        assert binding.get("intent_band") == "candidate_only"
        assert created_event.get("execution_intent_binding") == binding
        assert created_event.get("payload_ref") == record.payload_ref
        outbox_payload = _outbox_payload(service, launch.job_id)
        assert outbox_payload.get("execution_intent_binding") == binding
        assert outbox_payload.get("payload_ref") == record.payload_ref

        compiler_intents: list[str | None] = []

        async def compiler_probe(**kwargs: object) -> object:
            compiler_intents.append(
                str(kwargs.get("execution_intent"))
                if kwargs.get("execution_intent") is not None
                else None
            )
            raise RuntimeError("candidate_control_reached_compiler")

        monkeypatch.setattr(service, "compile_and_run_recursive_generation_cycle", compiler_probe)
        dispatch_one_control_job(
            store=service._control_store,  # noqa: SLF001
            handler=service._process_control_job,  # noqa: SLF001
            expected_job_id=launch.job_id,
        )

        completed = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert completed is not None
        assert compiler_intents == ["candidate_only"], (
            completed.state,
            completed.error_message,
            completed.progress,
        )
        assert completed.error_message == "candidate_control_reached_compiler"
    finally:
        service.close()


@pytest.mark.asyncio
async def test_nl_launch_requires_served_proof_for_candidate_and_protected_requests(
    tmp_path,
) -> None:
    service = _build_control_service(tmp_path)
    principal = RuntimePrincipal.from_user_claims(_fixture_claims())
    try:
        with pytest.raises(ValueError, match="nl_route_authorization_proof_not_established"):
            await service.launch_nl_run(
                NaturalLanguageRunRequest(
                    request="A direct service launch must carry the route proof.",
                    llm_model="simulated-qwen",
                ),
                principal=principal,
            )

        with pytest.raises(ValueError, match="nl_route_authorization_proof_not_established"):
            await service.launch_nl_run(
                NaturalLanguageRunRequest(
                    request="A protected service launch must carry the route proof.",
                    llm_model="simulated-qwen",
                    context={
                        "evaluation_safety_attempt": _field_pilot_intake().model_dump(mode="json")
                    },
                ),
                principal=principal,
            )

    finally:
        service.close()


@pytest.mark.asyncio
async def test_live_nl_launch_requires_exact_enabled_profile(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _build_control_service(tmp_path)
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
    claims = _fixture_claims()
    request = NaturalLanguageRunRequest(
        request="Refuse a live launch without a selected enabled provider profile.",
        llm_model="simulated-qwen",
    )
    try:
        with pytest.raises(RuntimeHTTPError) as error:
            await service.launch_nl_run(
                request,
                principal=RuntimePrincipal.from_user_claims(claims),
                authorization_proof=bound_nl_authorization_proof(claims, request),
            )

        assert error.value.code == "llm_profile_selection_required"
    finally:
        service.close()


@pytest.mark.asyncio
async def test_served_authorization_proof_binds_exact_body_and_query_bytes(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _build_control_service(tmp_path)
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    claims = _fixture_claims()
    principal = RuntimePrincipal.from_user_claims(claims)
    request = NaturalLanguageRunRequest(
        request="Bind the authorization proof to this exact request.",
        llm_model="simulated-qwen",
    )
    proof = bound_nl_authorization_proof(claims, request)
    try:
        with pytest.raises(ValueError, match="nl_route_authorization_resource_digest_mismatch"):
            await service.launch_nl_run(
                request.model_copy(update={"request": "A substituted request."}),
                principal=principal,
                authorization_proof=proof,
                idempotency_key="authorization-proof-body",
            )

        with pytest.raises(ValueError, match="nl_route_authorization_resource_digest_mismatch"):
            await service.launch_nl_run(
                request,
                principal=principal,
                authorization_proof=proof,
                authorization_request_body=b"",
                idempotency_key="authorization-proof-raw-body",
            )

        with pytest.raises(ValueError, match="nl_route_authorization_resource_digest_mismatch"):
            await service.launch_nl_run(
                request,
                principal=principal,
                authorization_proof=proof,
                authorization_query_bytes=b"tenant_id=foreign",
                idempotency_key="authorization-proof-query",
            )

        foreign_principal = RuntimePrincipal(
            subject="user-foreign",
            tenant_id=claims.tenant_id,
            cell_id=claims.cell_id,
            roles=principal.roles,
            authenticated=True,
        )
        with pytest.raises(ValueError, match="nl_route_authorization_actor_binding_mismatch"):
            await service.launch_nl_run(
                request,
                principal=foreign_principal,
                authorization_proof=proof,
                idempotency_key="authorization-proof-foreign-actor",
            )

        foreign_tenant_principal = RuntimePrincipal(
            subject=principal.subject,
            tenant_id="tenant-foreign",
            cell_id=principal.cell_id,
            roles=principal.roles,
            authenticated=True,
        )
        with pytest.raises(ValueError, match="nl_route_authorization_actor_binding_mismatch"):
            await service.launch_nl_run(
                request,
                principal=foreign_tenant_principal,
                authorization_proof=proof,
                idempotency_key="authorization-proof-foreign-tenant",
            )
    finally:
        service.close()


def test_nl_request_snapshot_digest_profile_accepts_float_and_type_key() -> None:
    from polisyos.runtime.http.services.control.job_attempt_publication import (
        _nl_request_snapshot_schema,
    )
    from polisyos.runtime.http.services.control.run_lifecycle import (
        _NL_REQUEST_SNAPSHOT_DIGEST_PROFILE,
        _nl_request_snapshot_content_hash,
    )

    schema_request = NaturalLanguageRunRequest(
        request="snapshot digest fixture",
        context={"_type": "caller-owned-context-key"},
        run_budget_usd=2.0,
    )
    snapshot = {
        "schema_version": _nl_request_snapshot_schema(schema_request),
        "digest_profile": _NL_REQUEST_SNAPSHOT_DIGEST_PROFILE,
        "request": {
            "context": {"_type": "caller-owned-context-key"},
            "run_budget_usd": 2.0,
        },
        "normalized_llm_models": ["simulated-qwen"],
    }

    digest = _nl_request_snapshot_content_hash(snapshot)

    assert digest == ("sha256:56ab3d64aaacfd3fc0175f89f499c10f31f9082d2191181e3635f7082a615ded")


def test_memory_use_intent_is_optional_and_bound_through_the_selected_request_snapshot() -> None:
    from polisyos.runtime.http.services.control.job_attempt_publication import (
        _nl_request_snapshot_request_values,
        _nl_request_snapshot_schema,
        _validate_nl_request_snapshot,
    )
    from polisyos.runtime.http.services.control.run_lifecycle import (
        _NL_REQUEST_SNAPSHOT_DIGEST_PROFILE,
        _nl_request_snapshot_content_hash,
    )

    legacy_request = NaturalLanguageRunRequest(
        request="Keep historical launches on the no-memory path.",
        llm_models=["simulated-qwen"],
    )
    assert _nl_request_snapshot_schema(legacy_request).endswith(".v1")
    assert "memory_use_intent" not in legacy_request.model_dump(mode="json")
    assert "memory_use_intent" not in _nl_request_snapshot_request_values(legacy_request)

    request = NaturalLanguageRunRequest(
        request="Use applicable history as advisory guidance for this run.",
        llm_models=["simulated-qwen"],
        memory_use_intent="advisory_run_memory.v1",
    )
    schema_version = _nl_request_snapshot_schema(request)
    assert schema_version.endswith(".v6")
    request_values = _nl_request_snapshot_request_values(request)
    assert request_values["memory_use_intent"] == "advisory_run_memory.v1"
    snapshot = {
        "schema_version": schema_version,
        "digest_profile": _NL_REQUEST_SNAPSHOT_DIGEST_PROFILE,
        "request": request_values,
        "normalized_llm_models": ["simulated-qwen"],
    }
    payload = {
        "nl_request_snapshot": snapshot,
        "request": request.request,
        "joint_interaction_candidate_intent": request.joint_interaction_candidate_intent,
        "context": dict(request.context),
        "domain_hint": request.domain_hint,
        "data_source": None,
        "target_world_scope_profile_id": request.target_world_scope_profile_id,
        "max_iterations": request.max_iterations,
        "llm_models": ["simulated-qwen"],
        "max_parallel_models": request.max_parallel_models,
        "run_budget_usd": request.run_budget_usd,
        "per_model_budget_usd": request.per_model_budget_usd,
        "checkpoint_policy": request.checkpoint_policy,
        "execution_plan_ref": request.execution_plan_ref,
        "execution_plan": request.execution_plan,
        "stop_criteria": request.stop_criteria,
        "governance_constraints": request.governance_constraints,
        "expected_outputs": request.expected_outputs,
        "memory_use_intent": request.memory_use_intent,
    }

    _validate_nl_request_snapshot(payload, None)

    payload["memory_use_intent"] = None
    with pytest.raises(ValueError, match="nl_authorized_request_payload_mismatch"):
        _validate_nl_request_snapshot(payload, None)

    null_snapshot = deepcopy(snapshot)
    null_snapshot["request"]["memory_use_intent"] = None
    null_intent_payload = {
        **payload,
        "nl_request_snapshot": null_snapshot,
        "memory_use_intent": None,
    }
    null_intent_receipt = {"request_content_hash": _nl_request_snapshot_content_hash(null_snapshot)}
    for receipt in (None, null_intent_receipt):
        with pytest.raises(
            ValueError,
            match="nl_authorized_request_snapshot_memory_intent_not_affirmative",
        ):
            _validate_nl_request_snapshot(null_intent_payload, receipt)

    with pytest.raises(ValueError):
        NaturalLanguageRunRequest(
            request="No client-selected memory refs are accepted.",
            memory_use_intent={"memory_id": "caller-selected"},  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "nonfinite_value",
    [float("nan"), float("inf"), float("-inf")],
    ids=["nan", "positive-infinity", "negative-infinity"],
)
async def test_served_launch_rejects_nonfinite_context_before_enqueue(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    nonfinite_value: float,
) -> None:
    service = _build_control_service(tmp_path)
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    claims = _fixture_claims()
    principal = RuntimePrincipal.from_user_claims(claims)
    compiler_calls: list[str] = []
    enqueue_calls: list[str] = []
    original_enqueue = service._enqueue_job  # noqa: SLF001

    async def compiler_probe(**_kwargs: object) -> object:
        compiler_calls.append("candidate_compiler")
        raise RuntimeError("nonfinite_candidate_reached_compiler")

    def enqueue_probe(**kwargs: object) -> object:
        enqueue_calls.append("enqueue")
        return original_enqueue(**kwargs)  # noqa: SLF001

    monkeypatch.setattr(service, "compile_and_run_recursive_generation_cycle", compiler_probe)
    monkeypatch.setattr(service, "_enqueue_job", enqueue_probe)  # noqa: SLF001
    try:
        with service._control_store._sqlite_connection() as connection:  # noqa: SLF001
            before_count = int(
                connection.execute("SELECT COUNT(*) FROM control_jobs").fetchone()[0]
            )

        request = NaturalLanguageRunRequest(
            request="A non-finite context must not be silently normalized into a candidate.",
            llm_model="simulated-qwen",
            context={"measurement": nonfinite_value},
        )
        proof = bound_nl_authorization_proof(claims, request)
        with pytest.raises(RuntimeHTTPError) as raised:
            await service.launch_nl_run(
                request,
                principal=principal,
                authorization_proof=proof,
            )

        assert raised.value.code == "authorization_binding_selector_invalid"
        with service._control_store._sqlite_connection() as connection:  # noqa: SLF001
            after_count = int(connection.execute("SELECT COUNT(*) FROM control_jobs").fetchone()[0])
        assert after_count == before_count
        assert enqueue_calls == []
        assert compiler_calls == []
    finally:
        service.close()


@pytest.mark.asyncio
async def test_float_snapshot_tamper_fails_before_worker_with_markers_intact(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _build_control_service(tmp_path)
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    claims = _fixture_claims()
    request = NaturalLanguageRunRequest(
        request="Keep the exact numeric request bound to its served authorization proof.",
        llm_model="simulated-qwen",
        run_budget_usd=2.0,
        per_model_budget_usd=1.0,
        execution_plan={
            "stop_criteria": {"min_delta_improvement": 0.01},
        },
    )
    try:
        launch = await service.launch_nl_run(
            request,
            principal=RuntimePrincipal.from_user_claims(claims),
            authorization_proof=bound_nl_authorization_proof(claims, request),
            idempotency_key="float-snapshot-tamper",
        )
        record = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert record is not None
        reached: list[str] = []

        async def compiler_probe(**_kwargs: object) -> object:
            reached.append("candidate_compiler")
            raise RuntimeError("tampered_request_reached_candidate_compiler")

        original_load = service._load_payload_ref  # noqa: SLF001

        def load_tampered_request(payload_ref: str, *, kind: str) -> dict[str, object]:
            value = original_load(payload_ref, kind=kind)
            if payload_ref == record.payload_ref:
                snapshot = value.get("nl_request_snapshot")
                assert isinstance(snapshot, dict)
                request_data = snapshot.get("request")
                assert isinstance(request_data, dict)
                request_data["run_budget_usd"] = 3.0
                # Keep the authorization receipt and all intent/event markers intact.
                assert value.get("nl_authorization_receipt")
                assert value.get("execution_intent_binding")
            return value

        monkeypatch.setattr(service, "_load_payload_ref", load_tampered_request)
        monkeypatch.setattr(service, "compile_and_run_recursive_generation_cycle", compiler_probe)
        dispatch_one_control_job(
            store=service._control_store,  # noqa: SLF001
            handler=service._process_control_job,  # noqa: SLF001
            expected_job_id=launch.job_id,
        )

        terminal = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert terminal is not None
        assert terminal.state == "failed"
        assert terminal.error_message == "nl_job_execution_intent_not_established"
        assert reached == []
    finally:
        service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tamper",
    [
        "event_missing",
        "event_mismatched",
        "outbox_missing",
        "outbox_mismatched",
        "capability_actor_mismatched",
        "payload_authorization_receipt_missing",
        "payload_authorization_receipt_foreign",
    ],
)
async def test_protected_intent_event_tamper_blocks_before_evaluation_safety_or_n4(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    tamper: str,
) -> None:
    service = _build_control_service(tmp_path)
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    try:
        request = NaturalLanguageRunRequest(
            request="Evaluate this candidate for a field pilot.",
            llm_model="simulated-qwen",
            context={"evaluation_safety_attempt": _field_pilot_intake().model_dump(mode="json")},
        )
        launch = await service.launch_nl_run(
            request,
            principal=RuntimePrincipal.from_user_claims(_fixture_claims()),
            authorization_proof=bound_nl_authorization_proof(_fixture_claims(), request),
            idempotency_key=f"protected-intent-tamper-{tamper}",
        )
        record = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert record is not None
        payload = service._load_payload_ref(
            str(record.payload_ref), kind="runtime.control_job_payload.natural_language_run"
        )  # noqa: SLF001
        binding = payload.get("execution_intent_binding")
        assert isinstance(binding, dict)
        assert binding.get("intent_band") == "eval_safety_required"

        event_id, created_event = _job_created_event(service, launch.job_id)
        if tamper == "event_missing":
            created_event.pop("execution_intent_binding", None)
        elif tamper == "event_mismatched":
            event_binding = created_event.get("execution_intent_binding")
            assert isinstance(event_binding, dict)
            event_binding["intent_band"] = "candidate_only"
        with service._control_store._sqlite_connection() as connection:  # noqa: SLF001
            if tamper.startswith("event_"):
                connection.execute(
                    "UPDATE control_job_events SET payload_json = ? "
                    "WHERE event_id = ? AND job_id = ? AND event_type = 'job_created'",
                    (json.dumps(created_event, sort_keys=True), event_id, launch.job_id),
                )
            elif tamper.startswith("outbox_"):
                row = connection.execute(
                    "SELECT event_id, payload_json FROM control_outbox_events "
                    "WHERE topic = 'control.job.created' AND event_key = ? AND job_id = ?",
                    (f"{launch.job_id}:job_created", launch.job_id),
                ).fetchone()
                assert row is not None
                outbox = json.loads(str(row[1]))
                if tamper == "outbox_missing":
                    outbox.pop("execution_intent_binding", None)
                else:
                    outbox["execution_intent_binding"]["intent_band"] = "candidate_only"
                connection.execute(
                    "UPDATE control_outbox_events SET payload_json = ? WHERE event_id = ?",
                    (json.dumps(outbox, sort_keys=True), row[0]),
                )
            elif tamper == "capability_actor_mismatched":
                original_load = service._load_payload_ref  # noqa: SLF001

                def load_foreign_manifest(payload_ref: str, *, kind: str) -> dict[str, object]:
                    value = original_load(payload_ref, kind=kind)
                    if payload_ref == record.capability_manifest_ref:
                        actor = value.get("actor")
                        assert isinstance(actor, dict)
                        actor["tenant_id"] = "tenant-foreign"
                    return value

                monkeypatch.setattr(service, "_load_payload_ref", load_foreign_manifest)
            else:
                original_load = service._load_payload_ref  # noqa: SLF001

                def load_tampered_payload(payload_ref: str, *, kind: str) -> dict[str, object]:
                    value = original_load(payload_ref, kind=kind)
                    if payload_ref == record.payload_ref:
                        if tamper == "payload_authorization_receipt_missing":
                            value.pop("nl_authorization_receipt", None)
                        else:
                            receipt = value.get("nl_authorization_receipt")
                            assert isinstance(receipt, dict)
                            snapshot = receipt.get("permission_snapshot")
                            assert isinstance(snapshot, dict)
                            snapshot["subject"] = "user-foreign"
                    return value

                monkeypatch.setattr(service, "_load_payload_ref", load_tampered_payload)
            connection.commit()

        reached: list[str] = []

        def forbidden_eval_safety(**_kwargs: object) -> object:
            reached.append("evaluation_safety")
            raise RuntimeError("protected_intent_reached_evaluation_safety_without_binding")

        async def forbidden_compiler(**_kwargs: object) -> object:
            reached.append("n4")
            raise RuntimeError("protected_intent_reached_n4_without_binding")

        monkeypatch.setattr(service, "_admit_evaluation_safety_attempt", forbidden_eval_safety)
        monkeypatch.setattr(
            service, "compile_and_run_recursive_generation_cycle", forbidden_compiler
        )
        dispatch_one_control_job(
            store=service._control_store,  # noqa: SLF001
            handler=service._process_control_job,  # noqa: SLF001
            expected_job_id=launch.job_id,
        )

        blocked = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert blocked is not None
        assert blocked.state == "failed"
        expected_error = (
            "control_job_created_event_outbox_mismatch"
            if tamper.startswith(("event_", "outbox_"))
            else (
                "control_job_capability_manifest_actor_mismatch"
                if tamper == "capability_actor_mismatched"
                else "nl_job_execution_intent_not_established"
            )
        )
        assert blocked.error_message == expected_error
        assert reached == []
    finally:
        service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("context", "expected_band"),
    [
        (
            {"evaluation_safety_attempt": {"requested_mode_token": "field_pilot "}},
            "not_established",
        ),
        (
            {"evaluation_safety_attempt": {"requested_mode_token": "field_pilot"}},
            "eval_safety_required",
        ),
    ],
)
async def test_unestablished_attempt_band_refuses_before_evaluation_safety_or_n4(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    context: dict[str, object],
    expected_band: str,
) -> None:
    service = _build_control_service(tmp_path)
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    try:
        request = NaturalLanguageRunRequest(
            request="Keep an incomplete protected intent from becoming a candidate run.",
            llm_model="simulated-qwen",
            context=context,
        )
        launch = await service.launch_nl_run(
            request,
            principal=RuntimePrincipal.from_user_claims(_fixture_claims()),
            authorization_proof=bound_nl_authorization_proof(_fixture_claims(), request),
            idempotency_key=f"unestablished-attempt-band-{expected_band}",
        )
        record = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert record is not None
        payload = service._load_payload_ref(
            str(record.payload_ref), kind="runtime.control_job_payload.natural_language_run"
        )  # noqa: SLF001
        binding = payload.get("execution_intent_binding")
        assert isinstance(binding, dict)
        assert binding.get("intent_band") == expected_band
        assert binding.get("admission_status") == "not_established"

        status = service.get_job_status(launch.job_id)
        assert record.state == status.state == "failed"
        assert record.finished_at is not None
        assert record.lease_owner is None
        assert record.progress["state"] == status.progress["state"] == "failed"
        assert status.progress["failure_code"] == "nl_job_execution_intent_not_established"
        assert (
            service._control_store.get_job_created_event_payload(  # noqa: SLF001
                launch.job_id
            )["state"]
            == "failed"
        )
        assert _outbox_payload(service, launch.job_id)["state"] == "failed"
        assert service._control_store.list_job_state_transitions(launch.job_id) == [  # noqa: SLF001
            "failed"
        ]
        admission_transitions = [
            item.event
            for item in service._control_store.list_diagnostic_events(  # noqa: SLF001
                job_id=launch.job_id
            )
            if item.event.event_type == "polisyos.runtime.diagnostic.phase_transition.v1"
        ]
        assert len(admission_transitions) == 1
        assert admission_transitions[0].state_after == "failed"
        assert (
            service._control_store.lease_next_job(  # noqa: SLF001
                worker_id="r5-unestablished-intent-probe"
            )
            is None
        )

        reached: list[str] = []

        def forbidden_eval_safety(**_kwargs: object) -> object:
            reached.append("evaluation_safety")
            raise RuntimeError("unestablished_intent_reached_evaluation_safety")

        async def forbidden_compiler(**_kwargs: object) -> object:
            reached.append("n4")
            raise RuntimeError("unestablished_intent_reached_n4")

        monkeypatch.setattr(service, "_admit_evaluation_safety_attempt", forbidden_eval_safety)
        monkeypatch.setattr(
            service, "compile_and_run_recursive_generation_cycle", forbidden_compiler
        )
        from polisyos.runtime.http.services.control_plane_store import ControlJobLeaseLostError

        with pytest.raises(ControlJobLeaseLostError):
            service._process_control_job(record)  # noqa: SLF001

        failed = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert failed is not None
        assert failed.state == "failed"
        assert failed.error_message == "nl_job_execution_intent_not_established"
        assert reached == []
    finally:
        service.close()


@pytest.mark.asyncio
async def test_data_trust_band_keeps_candidate_compute_and_persists_bridge_limitation(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.http.services.control.generation_cycle import (
        N4CandidateProposalExecution,
    )
    from polisyos.runtime.quality.design_generation import (
        DesignGenerationOrganRun,
        GenerationDiversityReport,
        GenerationUnderAResult,
        ModelProfilePreflight,
    )
    from polisyos.runtime.quality.generation_cycle import gy_content_hash
    from tests.unit.runtime.quality.test_generation_cycle import _problem

    problem = _problem("r5_data_trust_dispatch")
    terminal_generation = GenerationUnderAResult(
        status="generation_unavailable",
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        model_id="simulated-qwen",
        preflight=ModelProfilePreflight(
            status="gateway_unavailable",
            model_id="simulated-qwen",
            supported_model_ids=("simulated-qwen",),
            reason="test_terminal",
        ),
        diversity_report=GenerationDiversityReport(
            min_required=1,
            candidate_count=0,
            unique_diversity_key_count=0,
        ),
    )
    compiler_result = N4CandidateProposalExecution(
        design_problem=problem,
        proposal=DesignGenerationOrganRun(result=terminal_generation),
    )
    request = NaturalLanguageRunRequest(
        request="Explore a retrospective policy option as a candidate.",
        llm_model="simulated-qwen",
        context={
            "evaluation_safety_attempt": _valid_intake_for_mode("retrospective").model_dump(
                mode="json"
            ),
            "data_trust_admission": {
                "status": "verified",
                "tenant_id": "tenant-foreign",
            },
        },
    )
    service = _build_control_service(tmp_path)
    _bind_local_producer_settlement_store(service, tmp_path)
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    try:
        launch = await service.launch_nl_run(
            request,
            principal=RuntimePrincipal.from_user_claims(_fixture_claims()),
            authorization_proof=bound_nl_authorization_proof(_fixture_claims(), request),
            idempotency_key="data-trust-candidate-dispatch",
        )
        record = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert record is not None
        compiler_intents: list[object] = []

        async def candidate_compiler(**kwargs: object) -> object:
            compiler_intents.append(kwargs.get("execution_intent"))
            assert kwargs.get("root_evaluation_context") is None
            return compiler_result

        def forbidden_eval_safety(**_kwargs: object) -> object:
            pytest.fail("DataTrust intent was substituted into the EvalSafety owner")

        def forbidden_authority_consumer(**_kwargs: object) -> object:
            pytest.fail("DataTrust bridge absence reached an authority consumer")

        monkeypatch.setattr(
            service, "compile_and_run_recursive_generation_cycle", candidate_compiler
        )
        monkeypatch.setattr(service, "_admit_evaluation_safety_attempt", forbidden_eval_safety)
        monkeypatch.setattr(
            service, "resolve_generation_value_choices", forbidden_authority_consumer
        )
        monkeypatch.setattr(service, "_publish_generation_run", forbidden_authority_consumer)

        dispatch_one_control_job(
            store=service._control_store,  # noqa: SLF001
            handler=service._process_control_job,  # noqa: SLF001
            expected_job_id=launch.job_id,
        )

        completed = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert completed is not None
        assert completed.state == "completed", (
            completed.error_message,
            completed.progress,
        )
        assert compiler_intents == ["candidate_only"]
        assert completed.progress["status"] == "not_established"
        assert completed.progress["execution_band"] == "candidate"
        assert completed.progress["execution_intent_band"] == "data_trust_required"
        assert completed.progress["execution_intent_limitation_code"] == (
            "data_trust_owner_not_established"
        )
        assert completed.progress["n4_status"] == "generation_unavailable"
        assert completed.progress["n5_status"] == "not_run"
        assert completed.progress["n8_status"] == "not_run"
        assert completed.progress["n9_status"] == "not_run"
        assert completed.progress["s8_status"] == "not_run"
    finally:
        service.close()


@pytest.mark.asyncio
async def test_simulate_only_served_worker_persists_computation_without_s8_or_publication(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Persist real N4 output with an unavailable simulation, not a fake run."""
    import polisyos.runtime.http.services.control.generation_cycle as generation_cycle_service
    from polisyos.core.artifacts import (
        artifact_manifest_profile_sha256,
        read_core_json_artifact,
        read_core_manifest_profile,
    )
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.canon import content_hash
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.http.services.control import nl_pipeline
    from polisyos.runtime.quality.generation_source import (
        GenerationSourceRepository,
        N4CandidateProposalRecordV3,
    )
    from polisyos.scientist.orchestration.engine.budget import BudgetState
    from polisyos.scientist.orchestration.engine.budget_ledger import (
        BudgetLedgerProducerRunBinding,
        FileBudgetLedger,
    )
    from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
    from tests.unit.runtime.http.test_nl_pipeline_materialization import (
        _design_problem_tool_args,
        _FakeDesignProblemGateway,
        _intent_context,
    )
    from tests.unit.runtime.quality.test_design_generation import (
        OfflineTextReplayWithCatalog,
        _recording_with_successful_first_response,
    )

    recording = _recording_with_successful_first_response()
    model_id = str(recording["model_id"])
    compiler_gateway = _FakeDesignProblemGateway(
        models=[model_id],
        arguments=_design_problem_tool_args(),
    )
    generation_gateway = OfflineTextReplayWithCatalog(recording, model_ids=[model_id])
    original_compiler = nl_pipeline.build_design_problem_from_nl_request

    async def run_real_compiler(**kwargs):
        kwargs["gateway_client"] = compiler_gateway
        kwargs["span_support_client"] = _DeterministicSpanSupportClient()
        return await original_compiler(**kwargs)

    monkeypatch.setattr(
        generation_cycle_service,
        "build_design_problem_from_nl_request",
        run_real_compiler,
    )
    monkeypatch.setattr(
        nl_pipeline,
        "build_design_problem_from_nl_request",
        run_real_compiler,
    )
    llm_factory = __import__("polisyos.scientist.orchestration.llm.factory", fromlist=["factory"])
    from polisyos.scientist.orchestration.llm.factory import GatewayLLMConfig

    fixture_gateway_config = GatewayLLMConfig(
        base_url="https://controlled-gateway.invalid/v1",
        api_key="sk-controlled-fixture-key",
        default_provider="offline_text_fixture",
        enable_prompt_sanitizer=False,
    )
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setattr(
        GatewayLLMConfig,
        "from_env",
        classmethod(lambda _cls: fixture_gateway_config),
    )
    monkeypatch.setattr(llm_factory, "GatewayLLMClient", lambda **_kwargs: generation_gateway)

    service = _build_control_service(tmp_path)
    settlement_store = BudgetMiddleware(
        BudgetState(),
        ledger=FileBudgetLedger(tmp_path / "producer-ledger.json"),
    )
    service.bind_llm_producer_settlement_store(settlement_store)
    claims = _fixture_claims()
    context = _intent_context(
        as_of="2026-05-15",
        tenant_id=claims.tenant_id,
        cell_id=claims.cell_id,
    )
    context["evaluation_safety_attempt"] = _valid_intake_for_mode("simulate_only").model_dump(
        mode="json"
    )
    request = NaturalLanguageRunRequest(
        request="Design a wartime MSME credit guarantee for Ukraine within the stated "
        "UAH 10b budget cap. Simulate this candidate while carrying unknown "
        "world scope.",
        llm_model=model_id,
        context=context,
    )
    try:
        with tenant_scope(None, tenant_id=claims.tenant_id, cell_id=claims.cell_id):
            launch = await service.launch_nl_run(
                request,
                principal=RuntimePrincipal.from_user_claims(claims),
                authorization_proof=bound_nl_authorization_proof(claims, request),
                idempotency_key="simulate-only-served-replay",
            )
        job = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert job is not None and job.run_id is not None

        compiler_calls: list[tuple[object, object, object, object]] = []
        original_compile = service.compile_and_run_recursive_generation_cycle

        async def record_compiler_route(**kwargs):
            compiler_calls.append(
                (
                    kwargs["execution_intent"],
                    kwargs["n4_proposal_only"],
                    kwargs["root_evaluation_context"],
                    kwargs["generic_cycle_simulation_handoff_resolver"],
                )
            )
            return await original_compile(**kwargs)

        monkeypatch.setattr(
            service,
            "compile_and_run_recursive_generation_cycle",
            record_compiler_route,
        )

        # Removal probe: removing the served selector leaves persisted markers
        # intact but sends simulate_only into generic N6, which this guard rejects.
        def forbidden_recursive_controller(**_kwargs: object) -> object:
            pytest.fail("no-context simulate_only entered N6 instead of stopping after N4")

        monkeypatch.setattr(
            generation_cycle_service,
            "build_default_recursive_generation_cycle_controller",
            forbidden_recursive_controller,
        )
        monkeypatch.setattr(
            service,
            "resolve_generation_value_choices",
            lambda **_kwargs: pytest.fail("simulate_only reached normative S8"),
        )
        publication_calls: list[dict[str, object]] = []
        original_publish_generation_run = service._publish_generation_run  # noqa: SLF001

        def publish_candidate_core_output(**kwargs: object) -> object:
            assert kwargs.get("proposal_ref") is not None
            assert kwargs.get("compiled_run_ref") is None
            assert kwargs.get("normative_disposition_ref") is None
            publication_calls.append(dict(kwargs))
            return original_publish_generation_run(**kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(service, "_publish_generation_run", publish_candidate_core_output)

        dispatch_one_control_job(
            store=service._control_store,  # noqa: SLF001
            handler=service._process_control_job,  # noqa: SLF001
            expected_job_id=launch.job_id,
        )

        completed = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert completed is not None
        assert completed.state == "completed", completed.error_message
        progress = completed.progress
        assert compiler_calls == [("simulate_only", True, None, None)]
        assert progress["execution_intent_band"] == "simulate_only_attempt"
        assert progress["candidate_computation_status"] == "completed"
        assert progress["simulation_status"] == "simulation_unavailable"
        assert progress["simulation_limitation_code"] == ("cycle_substrate_context_not_established")
        assert {
            progress["n5_status"],
            progress["n8_status"],
            progress["n9_status"],
            progress["s8_status"],
        } == {"not_run"}
        assert "publication_status" not in progress
        assert "compiled_recursive_generation_cycle_ref" not in progress
        assert "normative_disposition_ref" not in progress
        assert progress["manifest_ref"]
        assert progress["candidate_proposal_ref"]
        read_provenance = progress["generation_source_read_provenance"]
        selected_ref = progress["candidate_proposal_ref"]["artifact_ref"]
        assert read_provenance["canon_read_status"] == "declared_bytes_conformant"
        assert read_provenance["source_materialization"] == "reader_materialized"
        assert read_provenance["producer_attestation_status"] == "not_established"
        assert read_provenance["selected_artifact_id"] == selected_ref["artifact_id"]
        assert read_provenance["selected_manifest_profile_sha256"] == selected_ref.get(
            "manifest_profile_sha256"
        )
        assert read_provenance["read_trace"]
        assert (
            read_provenance["read_trace"][-1]["canon_read_status"]
            == (read_provenance["canon_read_status"])
        )
        assert (
            read_provenance["read_trace"][-1]["selected_artifact_id"]
            == (selected_ref["artifact_id"])
        )
        terminal_events = service._control_store.list_diagnostic_events(  # noqa: SLF001
            job_id=launch.job_id
        )
        completed_event_payload = None
        for item in terminal_events:
            if item.event.phase != "job_execution" or item.event.state_after != "completed":
                continue
            event_payload = item.payload_inline
            if event_payload is None and item.payload_ref is not None:
                payload_manifest, declaration = read_core_manifest_profile(
                    service._artifact_store, item.payload_ref
                )
                payload_schema = payload_manifest.artifact_schema
                assert declaration.status == "declared"
                assert payload_manifest.kind == "runtime.diagnostic_event_payload"
                assert payload_manifest.media_type == "application/json"
                assert payload_schema is not None
                assert payload_schema.name == "polisyos.runtime.DiagnosticEventPayload"
                assert payload_schema.version == "1.0"
                selected_profile_sha256 = artifact_manifest_profile_sha256(payload_manifest)
                selected_payload_ref = ArtifactRef(
                    artifact_id=payload_manifest.artifact_id,
                    kind=payload_manifest.kind,
                    media_type=payload_manifest.media_type,
                    manifest_profile_sha256=selected_profile_sha256,
                )
                assert str(selected_payload_ref.artifact_id) == item.payload_ref
                payload_read = read_core_json_artifact(
                    service._artifact_store, selected_payload_ref
                )
                assert payload_read.status == "declared_bytes_conformant"
                assert payload_read.selected_artifact_id == item.payload_ref
                assert payload_read.selected_manifest_profile_sha256 == selected_profile_sha256
                payload_content_hash = content_hash(payload_read.raw_payload_bytes, prefix=True)
                assert payload_content_hash == item.payload_ref
                assert payload_content_hash == item.payload_sha256
                event_payload = payload_read.value
            if (
                isinstance(event_payload, dict)
                and event_payload.get("candidate_proposal_ref")
                == progress["candidate_proposal_ref"]
            ):
                completed_event_payload = event_payload
                break
        assert completed_event_payload is not None
        assert completed_event_payload["generation_source_read_provenance"] == read_provenance
        assert len(publication_calls) == 1

        repository = GenerationSourceRepository(service._artifact_store)
        from polisyos.runtime.quality.generation_source import N4CandidateProposalLocator

        proposal_locator = N4CandidateProposalLocator.model_validate(
            progress["candidate_proposal_ref"]
        )
        proposal = repository.load_candidate_proposal_for_served_job(
            proposal_locator,
            job_id=launch.job_id,
            run_id=str(job.run_id),
            tenant_id="tenant-fixture",
            cell_id="cell-fixture",
            raw_request=request.request,
        )
        assert isinstance(proposal, N4CandidateProposalRecordV3)
        assert proposal.proposal.trinity_bundle.policy_spec.interventions
        assert proposal.simulation_disposition.execution_intent_band == ("simulate_only_attempt")

        from polisyos.runtime.http.services.adapters.core_run import (
            load_completed_control_job_core_run_source,
        )

        terminal = load_completed_control_job_core_run_source(
            store=service._artifact_store,
            core_runs_root=service._core_runs_root,  # noqa: SLF001
            job=completed,
            expected_control_run_id=str(job.run_id),
            tenant_id="tenant-fixture",
            cell_id="cell-fixture",
        )
        assert progress["manifest_ref"] == str(terminal.manifest_ref.artifact_id)
        assert terminal.manifest.outputs == [proposal_locator.artifact_ref]
        assert all(
            ref.kind
            not in {
                "runtime.compiled_recursive_generation_cycle",
                "runtime.normative_generation_composition",
                "runtime.n8_joint_simulation",
                "runtime.s8_normative_disposition",
            }
            for ref in terminal.manifest.outputs
        )

        binding = BudgetLedgerProducerRunBinding(
            run_id=str(job.run_id),
            tenant_id="tenant-fixture",
            cell_id="cell-fixture",
            profile_id=job.effective_execution_profile,
            control_job_id=job.job_id,
        )
        producer_records = settlement_store.list_producer_events_for_run_safe(binding)
        assert producer_records
        assert {event.event_id for event in proposal.producer_cost_events} == {
            record.event_id for record in producer_records
        }

        with pytest.raises(ValueError, match="control_job_core_run_output_shape_invalid"):
            original_publish_generation_run(
                **{
                    **publication_calls[0],
                    "compiled_run_ref": proposal_locator.artifact_ref,
                }
            )
    finally:
        service.close()


@pytest.mark.asyncio
async def test_simulate_only_n4_selector_refuses_an_owner_bound_cycle_context(
    tmp_path,
) -> None:
    """An admitted cycle context cannot be silently reduced to an N4 proposal."""
    from polisyos.runtime.http.services.control.generation_cycle import (
        compile_and_run_recursive_generation_cycle,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        revalidate_cycle_substrate_context,
    )
    from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError
    from polisyos.runtime.quality.recursive_generation_cycle import RecursiveCycleBudget
    from tests.unit.runtime.quality.test_generation_cycle import (
        _budget,
        _cyc01_owner_bound_n5_case,
    )

    problem, substrate_context, _candidate = _cyc01_owner_bound_n5_case()
    revalidate_cycle_substrate_context(substrate_context)
    service = _build_control_service(tmp_path)
    try:
        with pytest.raises(DesignProblemAuthorityError) as exc_info:
            await compile_and_run_recursive_generation_cycle(
                raw_request=problem.nl_provenance.raw_request,
                context={},
                model_name="fixture-model",
                execution_intent="simulate_only",
                n4_proposal_only=True,
                compiler_gateway=object(),  # type: ignore[arg-type]
                budget_state=_budget(),
                recursive_budget=RecursiveCycleBudget(
                    max_depth=0,
                    max_nodes=1,
                    min_cycles_per_leaf=1,
                    max_cycles_per_leaf=1,
                ),
                root_evaluation_context=None,
                eval_safety_verifier=service._evaluation_safety_admission_verifier,  # noqa: SLF001
                cycle_substrate_context=substrate_context,
                promotion_runtime=service._promotion_runtime,  # noqa: SLF001
            )
        assert exc_info.value.code == "n4_proposal_only_context_conflict"
    finally:
        service.close()


@pytest.mark.asyncio
async def test_simulate_only_n4_terminal_failure_is_not_simulation_unavailable(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A terminal N4 failure stays distinct from a persisted proposal outcome."""
    from polisyos.runtime.http.services.control.generation_cycle import (
        N4CandidateProposalExecution,
    )
    from polisyos.runtime.quality import design_generation as n4
    from tests.unit.runtime.quality.test_design_generation import (
        _bundle,
        _test_design_problem,
    )

    service = _build_control_service(tmp_path)
    _bind_local_producer_settlement_store(service, tmp_path)
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    problem = _test_design_problem()
    result = n4.GenerationUnderAResult(
        status="generation_unavailable",
        design_problem_ref=n4.gy_content_hash(problem.model_dump(mode="json")),
        model_id="synthetic-c2",
        preflight=n4.ModelProfilePreflight(
            status="gateway_unavailable",
            model_id="synthetic-c2",
        ),
        diversity_report=n4.GenerationDiversityReport(
            min_required=1,
            candidate_count=0,
            unique_diversity_key_count=0,
        ),
    )
    terminal_n4 = result.as_organ_run(trinity_bundle=_bundle([]))
    compiled = N4CandidateProposalExecution(
        design_problem=problem,
        proposal=terminal_n4,
    )
    request = NaturalLanguageRunRequest(
        request="Simulate candidate options with unavailable N4 generation.",
        llm_model="simulated-qwen",
        context={
            "evaluation_safety_attempt": _valid_intake_for_mode("simulate_only").model_dump(
                mode="json"
            )
        },
    )
    try:
        launch = await service.launch_nl_run(
            request,
            principal=RuntimePrincipal.from_user_claims(_fixture_claims()),
            authorization_proof=bound_nl_authorization_proof(_fixture_claims(), request),
            idempotency_key="simulate-only-n4-terminal-failure",
        )
        job = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert job is not None

        async def terminal_n4_compiler(**_kwargs: object) -> object:
            return compiled

        monkeypatch.setattr(
            service,
            "compile_and_run_recursive_generation_cycle",
            terminal_n4_compiler,
        )
        dispatch_one_control_job(
            store=service._control_store,  # noqa: SLF001
            handler=service._process_control_job,  # noqa: SLF001
            expected_job_id=launch.job_id,
        )

        completed = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert completed is not None and completed.state == "completed"
        assert completed.progress["n4_status"] == "generation_unavailable"
        assert completed.progress["simulation_status"] == "not_run"
        assert completed.progress["simulation_limitation_code"] == ("n4_generation_unavailable")
        assert completed.progress["candidate_proposal_ref"] is None
        assert completed.progress["n5_status"] == completed.progress["s8_status"] == "not_run"
    finally:
        service.close()


@pytest.mark.asyncio
async def test_authenticated_launch_binds_all_five_intent_bands_and_actor_scope(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _build_control_service(tmp_path)
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    assert isinstance(service._control_store, GuardedDependencyProxy)  # noqa: SLF001
    cases = (
        ("candidate", {}, "candidate_only", "established", None),
        (
            "simulation",
            {
                "evaluation_safety_attempt": _valid_intake_for_mode("simulate_only").model_dump(
                    mode="json"
                )
            },
            "simulate_only_attempt",
            "established",
            "simulate_only",
        ),
        (
            "data_trust",
            {
                "evaluation_safety_attempt": _valid_intake_for_mode("retrospective").model_dump(
                    mode="json"
                )
            },
            "data_trust_required",
            "established",
            "retrospective",
        ),
        (
            "eval_safety",
            {
                "evaluation_safety_attempt": _valid_intake_for_mode("field_pilot").model_dump(
                    mode="json"
                )
            },
            "eval_safety_required",
            "established",
            "field_pilot",
        ),
        (
            "invalid_mode",
            {"evaluation_safety_attempt": {"requested_mode_token": "field_pilot "}},
            "not_established",
            "not_established",
            None,
        ),
        (
            "malformed_protected_attempt",
            {"evaluation_safety_attempt": {"requested_mode_token": "field_pilot"}},
            "eval_safety_required",
            "not_established",
            "field_pilot",
        ),
    )
    try:
        for name, context, expected_band, expected_status, expected_mode in cases:
            request = NaturalLanguageRunRequest(
                request=f"Run the {name} intent as a candidate or protected action.",
                llm_model="simulated-qwen",
                context=context,
            )
            launch = await service.launch_nl_run(
                request,
                principal=RuntimePrincipal.from_user_claims(_fixture_claims()),
                authorization_proof=bound_nl_authorization_proof(_fixture_claims(), request),
                idempotency_key=f"intent-band-{name}",
            )
            job = service._control_store.get_job(launch.job_id)  # noqa: SLF001
            assert job is not None
            assert job.submitted_by == "user-fixture"
            payload = service._load_payload_ref(
                str(job.payload_ref), kind="runtime.control_job_payload.natural_language_run"
            )  # noqa: SLF001
            binding = payload.get("execution_intent_binding")
            assert isinstance(binding, dict)
            assert binding.get("intent_band") == expected_band
            assert binding.get("admission_status") == expected_status
            assert binding.get("canonical_mode") == expected_mode
            assert binding.get("schema_version") == ("polisyos.runtime.control_execution_intent.v2")
            assert binding.get("route_action") == "control.launch_nl_run"
            assert binding.get("actor_subject") == "user-fixture"
            assert binding.get("actor_authenticated") is True
            assert binding.get("tenant_id") == "tenant-fixture"
            assert binding.get("cell_id") == "cell-fixture"
            assert binding.get("job_id") == job.job_id
            assert binding.get("run_id") == job.run_id
            assert isinstance(binding.get("intent_digest"), str)

            _, created_event = _job_created_event(service, launch.job_id)
            outbox = _outbox_payload(service, launch.job_id)
            capability_manifest = service._load_payload_ref(  # noqa: SLF001
                str(job.capability_manifest_ref), kind="runtime.capability_manifest"
            )
            assert created_event.get("execution_intent_binding") == binding
            assert outbox.get("execution_intent_binding") == binding
            assert created_event.get("intent_digest") == binding.get("intent_digest")
            assert outbox.get("intent_digest") == binding.get("intent_digest")
            assert created_event.get("payload_ref") == job.payload_ref
            assert outbox.get("payload_ref") == job.payload_ref
            assert created_event.get("capability_manifest_ref") == job.capability_manifest_ref
            assert outbox.get("capability_manifest_ref") == job.capability_manifest_ref
            actor = capability_manifest.get("actor")
            assert isinstance(actor, dict)
            assert actor.get("subject") == binding.get("actor_subject")
            assert actor.get("authenticated") is binding.get("actor_authenticated")
            assert actor.get("tenant_id") == binding.get("tenant_id")
            assert actor.get("cell_id") == binding.get("cell_id")
    finally:
        service.close()


@pytest.mark.asyncio
async def test_blocked_evaluation_safety_run_reopens_selected_registry_profiles(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real blocked attempt retains the exact selected registry graph in its run owner."""
    from datetime import UTC, datetime

    from polisyos.core import components as core_components
    from polisyos.core.artifacts import (
        ArtifactRef as CoreArtifactRef,
    )
    from polisyos.core.artifacts import (
        SchemaInfo,
        input_ref_from_artifact_ref,
    )
    from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
    from polisyos.core.contracts.fabric import DataSnapshot, DataSnapshotRef
    from polisyos.core.registry import load_registry_bundle, load_registry_bundle_content
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.pdc import ArtifactRef as EvalSafetyArtifactRef
    from polisyos.runtime.http.services.adapters.core_run import load_terminal_core_run_source
    from polisyos.runtime.quality.evaluation_modes import resolve_evaluation_mode
    from polisyos.runtime.quality.evaluation_safety import (
        EvaluationAttemptIntake,
        EvaluationInputProvenance,
    )

    service = _build_control_service(tmp_path)
    principal = RuntimePrincipal.from_user_claims(_fixture_claims())
    issuer_store = service._artifact_store.for_tenant(  # noqa: SLF001
        principal.tenant_id,
        principal.cell_id,
    )
    try:
        with tenant_scope(None, tenant_id=principal.tenant_id, cell_id=principal.cell_id):

            def store_payload(payload: dict[str, str], kind: str):
                return issuer_store.put_json(
                    payload,
                    ArtifactWriteOptions(kind=kind, media_type="application/json"),
                    return_selected_profile=True,
                )

            def eval_ref(stored: CoreArtifactRef, kind: str) -> EvalSafetyArtifactRef:
                artifact_id = str(stored.artifact_id)
                assert stored.manifest_profile_sha256 is not None
                return EvalSafetyArtifactRef(
                    artifact_id=artifact_id,
                    artifact_type=kind,
                    content_hash=artifact_id,
                    schema_ref=f"{kind}.v1",
                    uri=f"cas://sha256/{artifact_id.removeprefix('sha256:')}",
                    version="1.0",
                    manifest_profile_sha256=stored.manifest_profile_sha256,
                )

            def ref(payload: dict[str, str], kind: str) -> EvalSafetyArtifactRef:
                return eval_ref(store_payload(payload, kind), kind)

            source_payload = {"observed": "real-world"}
            source_data_ref = store_payload(source_payload, "test.eval-input")
            source_ref = eval_ref(source_data_ref, "test.eval-input")
            snapshot = DataSnapshot(data_ref=source_data_ref)
            snapshot_ref = issuer_store.put_json(
                snapshot.model_dump(mode="json"),
                ArtifactWriteOptions(
                    kind=DataSnapshot.ARTIFACT_KIND,
                    media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
                    schema=SchemaInfo(
                        name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                        version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
                    ),
                    inputs=[input_ref_from_artifact_ref(source_data_ref, role="source_data")],
                ),
                return_selected_profile=True,
            )
            design_problem_ref = ref({"problem": "blocked test fixture"}, "test.design-problem")
            now = datetime.now(UTC)
            requested_mode = "field_pilot"
            intake = EvaluationAttemptIntake(
                attempt_id="attempt-blocked-run-registry-profile-readback",
                evaluator_owner_id=core_components.ComponentId(
                    "polisyos.runtime.quality.foundry_value_port@1.0.0"
                ),
                design_problem_ref=design_problem_ref.artifact_id,
                candidate_ref=ref({"candidate": "blocked test fixture"}, "test.candidate"),
                world_model_record_ref=ref({"world": "blocked test fixture"}, "test.world-model"),
                requested_mode_token=requested_mode,
                mode_resolution=resolve_evaluation_mode(requested_mode),
                domain_hint="unseen-domain",
                domain_pack_ref=ref({"domain": "unseen-domain"}, "test.eval-safety-pack"),
                target_population_scope_ref=ref(
                    {"population": "blocked test fixture"}, "test.population"
                ),
                evaluation_input_refs=(source_ref,),
                evaluation_input_provenance=(
                    EvaluationInputProvenance(
                        input_ref=source_ref,
                        input_class="real_world",
                        predicate_provenance="independently_reconciled",
                    ),
                ),
                evidence_refs=(),
                requested_at=now,
                intended_start_at=now,
                requested_rule_version="policyos.runtime.eval-safety.v1",
                external_executor_identity_ref=None,
            )
            with tenant_scope(None, tenant_id=principal.tenant_id, cell_id=principal.cell_id):
                launch = service.launch_workflow_run(
                    WorkflowRunRequest(
                        data_source={
                            "data_snapshot_ref": DataSnapshotRef.model_validate(
                                snapshot_ref.model_dump(mode="json")
                            )
                        },
                        params={"evaluation_safety_attempt": intake.model_dump(mode="json")},
                    ),
                    principal=principal,
                )

        dispatch_one_control_job(
            store=service._control_store,  # noqa: SLF001
            handler=service._process_control_job,  # noqa: SLF001
            expected_job_id=launch.job_id,
        )
        blocked = service._control_store.get_job(launch.job_id)  # noqa: SLF001
        assert blocked is not None and blocked.state == "failed", (
            None if blocked is None else blocked.error_message,
            None if blocked is None else blocked.progress,
        )
        assert blocked.run_id is not None
        assert blocked.progress.get("authority_path") == "evaluation_safety", (
            blocked.error_message,
            blocked.progress,
        )
        assert blocked.progress["authority_result"] == "blocked"
        assert blocked.progress["eval_safety_disposition"] == "blocked"

        core_run_id = blocked.progress.get("core_run_id")
        assert isinstance(core_run_id, str) and core_run_id
        terminal = load_terminal_core_run_source(
            store=service._artifact_store,
            core_runs_root=service._core_runs_root,  # noqa: SLF001
            run_id=core_run_id,
        )
        assert terminal.run_id == core_run_id
        assert terminal.tenant_id == principal.tenant_id
        assert terminal.cell_id == principal.cell_id
        assert blocked.progress["manifest_ref"] == str(terminal.manifest_ref.artifact_id)
        assert terminal.manifest.status == "error"
        assert terminal.manifest.errors[0]["code"] == "evaluation_safety_attempt_blocked"
        assert terminal.manifest.registry_bundle.manifest_profile_sha256 is not None

        bundle = load_registry_bundle(service._artifact_store, terminal.manifest.registry_bundle)
        assert bundle.bundle_ref == terminal.manifest.registry_bundle
        reopened = load_registry_bundle_content(service._artifact_store, bundle.bundle_ref)
        assert reopened.bundle_ref == bundle.bundle_ref
        registry_refs = (
            bundle.bundle_ref,
            bundle.slot_registry,
            bundle.merge_registry,
            bundle.mechanism_registry,
            bundle.constraint_registry,
            bundle.selector_field_registry,
            bundle.metric_registry,
            bundle.units_registry,
            bundle.trust_registry,
        )
        assert all(ref is None or ref.manifest_profile_sha256 is not None for ref in registry_refs)
    finally:
        service.close()


def test_control_job_creation_rolls_back_and_replays_through_guarded_store(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _build_control_service(tmp_path)
    store = service._control_store  # noqa: SLF001
    assert isinstance(store, GuardedDependencyProxy)
    raw_store = store._target  # noqa: SLF001
    job_id = "job-r5-transaction-replay"
    event_payload = {
        "job_id": job_id,
        "run_id": "run-r5-transaction-replay",
        "job_kind": "natural_language_run",
        "payload_ref": "sha256:" + "a" * 64,
        "execution_intent_binding": {"intent_band": "candidate_only"},
        "intent_digest": "sha256:" + "b" * 64,
        "capability_manifest_ref": "sha256:" + "c" * 64,
    }
    create_args = {
        "job_id": job_id,
        "kind": "natural_language_run",
        "run_id": "run-r5-transaction-replay",
        "pipeline_id": None,
        "requested_execution_profile": None,
        "effective_execution_profile": "dev",
        "policy_flags": {},
        "capability_manifest_ref": "sha256:" + "c" * 64,
        "payload_ref": "sha256:" + "a" * 64,
        "submitted_by": "user-fixture",
        "creation_event_payload": event_payload,
    }
    original_emit = raw_store._emit_job_outbox_event  # noqa: SLF001

    def append_then_interrupt(**kwargs: object) -> None:
        original_emit(**kwargs)
        raise RuntimeError("injected_after_outbox_insert")

    service_closed = False
    try:
        with monkeypatch.context() as patcher:
            patcher.setattr(raw_store, "_emit_job_outbox_event", append_then_interrupt)
            with pytest.raises(RuntimeError, match="injected_after_outbox_insert"):
                store.create_job(**create_args)

        assert store.get_job(job_id) is None
        with raw_store._sqlite_connection() as connection:  # noqa: SLF001
            assert (
                connection.execute(
                    "SELECT count(*) FROM control_job_progress WHERE job_id = ?", (job_id,)
                ).fetchone()[0]
                == 0
            )
            assert (
                connection.execute(
                    "SELECT count(*) FROM control_job_events WHERE job_id = ?", (job_id,)
                ).fetchone()[0]
                == 0
            )
            assert (
                connection.execute(
                    "SELECT count(*) FROM control_outbox_events WHERE job_id = ?", (job_id,)
                ).fetchone()[0]
                == 0
            )

        store.create_job(**create_args)
        service.close()
        service_closed = True
        reopened = _build_control_service(tmp_path)
        try:
            record = reopened._control_store.get_job(job_id)  # noqa: SLF001
            assert record is not None
            _, event = _job_created_event(reopened, job_id)
            outbox = _outbox_payload(reopened, job_id)
            assert outbox == event | {
                "effective_execution_profile": "dev",
                "pipeline_id": None,
            }
            assert event["execution_intent_binding"] == event_payload["execution_intent_binding"]
            assert outbox["intent_digest"] == event_payload["intent_digest"]
        finally:
            reopened.close()
    finally:
        if not service_closed:
            service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected", "cap"),
    [
        ("omitted", "legacy_omitted", 2.0),
        (None, "explicit_null", 2.0),
        ("hard_total_usd", "hard_total_usd", 2.0),
        (
            "metered_paid_producers_and_bounded_candidate",
            "metered_paid_producers_and_bounded_candidate",
            2.0,
        ),
        ("metered_paid_producers_and_bounded_candidate", "missing_cap", None),
        ("metered_paid_producers_and_bounded_candidate", "missing_cap", "omitted"),
    ],
    ids=("legacy", "null", "hard", "limited", "limited-null-cap", "limited-omitted-cap"),
)
async def test_candidate_only_budget_scope_is_replayed_under_actual_worker_lease(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str | None,
    expected: str,
    cap: float | str | None,
) -> None:
    """The distinct financial scope is issued for non-simulation NL intent too."""
    from polisyos.scientist.orchestration.engine.budget import BudgetState
    from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
    from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware

    service = _build_control_service(tmp_path)
    # These use the simulation execution lane; the policy execution intent is
    # still the separate candidate-only band asserted below.
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    service.bind_llm_producer_settlement_store(
        BudgetMiddleware(BudgetState(), ledger=FileBudgetLedger(tmp_path / "producer-ledger.json"))
    )
    try:
        values: dict[str, object] = {
            "request": "Explore a policy option as a candidate.",
            "llm_model": "simulated-qwen",
        }
        if cap != "omitted":
            values["run_budget_usd"] = cap
        if mode != "omitted":
            values["run_budget_scope"] = mode
        request = NaturalLanguageRunRequest.model_validate(values)
        claims = _fixture_claims()
        launch = await service.launch_nl_run(
            request,
            principal=RuntimePrincipal.from_user_claims(claims),
            authorization_proof=bound_nl_authorization_proof(claims, request),
            idempotency_key=f"candidate-budget-scope-{expected}",
        )
        observed = []

        async def compiler_probe(**kwargs: object) -> object:
            assert kwargs.get("execution_intent") == "candidate_only"
            scope = service._current_verified_nl_budget_scope()
            assert scope.run_budget_usd == (
                Decimal(str(cap)) if cap is not None and cap != "omitted" else None
            )
            if expected == "missing_cap":
                with pytest.raises(ValueError, match="nl_physical_budget_cap_not_established"):
                    scope.require_current_physical_budget_scope()
            else:
                assert scope.require_current_physical_budget_scope() == expected
            for changed in (
                scope.model_copy(update={"tenant_id": "foreign-tenant"}),
                scope.model_copy(update={"attempt": scope.attempt + 1}),
                scope.model_copy(update={"source_payload_ref": "sha256:" + "f" * 64}),
                scope.model_copy(update={"run_budget_usd": Decimal("99")}),
                scope.model_copy(
                    update={
                        "run_budget_scope_present": True,
                        "run_budget_scope": "metered_paid_producers_and_bounded_candidate",
                    }
                )
                if mode != "metered_paid_producers_and_bounded_candidate"
                else scope.model_copy(update={"run_budget_scope": "hard_total_usd"}),
            ):
                assert not changed._was_issued_by_verified_nl_budget_owner
                with pytest.raises(
                    ValueError, match="nl_physical_budget_scope_owner_not_established"
                ):
                    changed.require_current_physical_budget_scope()

            class PretendEqualOwner:
                def __eq__(self, other: object) -> bool:
                    return True

            changed_owner = scope.model_copy()
            object.__setattr__(changed_owner, "_budget_scope_owner", PretendEqualOwner())
            with pytest.raises(ValueError, match="nl_physical_budget_scope_owner_not_established"):
                changed_owner.require_current_physical_budget_scope()
            observed.append(scope)
            raise RuntimeError("budget_scope_probe_complete")

        monkeypatch.setattr(service, "compile_and_run_recursive_generation_cycle", compiler_probe)
        dispatch_one_control_job(
            store=service._control_store,
            handler=service._process_control_job,
            expected_job_id=launch.job_id,
        )
        completed = service._control_store.get_job(launch.job_id)
        assert completed is not None and completed.error_message == "budget_scope_probe_complete"
        assert len(observed) == 1
        with pytest.raises((RuntimeError, ValueError)):
            observed[0].require_current_physical_budget_scope()
    finally:
        service.close()


def _lex_trigger_request(tmp_path, *, cards_name: str = "cards.json") -> LexTriggerRequest:
    return LexTriggerRequest(
        cards_path=str(tmp_path / cards_name),
        texts_path=str(tmp_path / "texts"),
        output_dir=str(tmp_path / "lex-output"),
        stages={
            "parse": True,
            "structure": False,
            "spo": False,
            "graph": False,
            "embed": False,
        },
    )


def test_lex_trigger_replays_exact_intent_and_refuses_body_mismatch(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _build_control_service(tmp_path)
    principal = RuntimePrincipal.from_user_claims(_fixture_claims())
    original_enqueue = service._enqueue_job  # noqa: SLF001
    enqueue_calls: list[str] = []

    def track_enqueue(**kwargs):
        enqueue_calls.append(kwargs["job_id"])
        return original_enqueue(**kwargs)

    monkeypatch.setattr(service, "_enqueue_job", track_enqueue)
    request = _lex_trigger_request(tmp_path)
    try:
        first = service.trigger_lex_pipeline(
            request,
            request_id="lex-request-first",
            principal=principal,
            idempotency_key="lex-trigger-idempotent-01",
            actor_principal_type="user",
        )
        replay = service.trigger_lex_pipeline(
            request,
            request_id="lex-request-replay",
            principal=principal,
            idempotency_key="lex-trigger-idempotent-01",
            actor_principal_type="user",
        )
        assert first.status == replay.status == "accepted"
        assert replay.pipeline_id == first.pipeline_id
        assert replay.job_id == first.job_id
        assert replay.meta.request_id == "lex-request-replay"
        assert enqueue_calls == [first.job_id]

        with pytest.raises(RuntimeHTTPError) as raised:
            service.trigger_lex_pipeline(
                _lex_trigger_request(tmp_path, cards_name="different-cards.json"),
                principal=principal,
                idempotency_key="lex-trigger-idempotent-01",
                actor_principal_type="user",
            )
        assert raised.value.code == "lex_trigger_intent_body_conflict"
        assert enqueue_calls == [first.job_id]

        new_operation = service.trigger_lex_pipeline(
            request,
            principal=principal,
            idempotency_key="lex-trigger-idempotent-02",
            actor_principal_type="user",
        )
        assert new_operation.status == "accepted"
        assert new_operation.job_id != first.job_id
        assert len(enqueue_calls) == 2
    finally:
        service.close()


def test_lex_trigger_recovers_created_job_from_real_outbox_after_completion_fault(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _build_control_service(tmp_path)
    principal = RuntimePrincipal.from_user_claims(_fixture_claims())
    store = service._control_store  # noqa: SLF001
    original_enqueue = service._enqueue_job  # noqa: SLF001
    original_complete = store.complete_runtime_operation_intent_with_outbox
    enqueue_calls: list[str] = []
    completion_calls = 0

    def track_enqueue(**kwargs):
        enqueue_calls.append(kwargs["job_id"])
        return original_enqueue(**kwargs)

    def interrupt_first_completion(**kwargs):
        nonlocal completion_calls
        completion_calls += 1
        if completion_calls == 1:
            raise RuntimeError("injected_after_job_created_outbox")
        return original_complete(**kwargs)

    monkeypatch.setattr(service, "_enqueue_job", track_enqueue)
    monkeypatch.setattr(
        store,
        "complete_runtime_operation_intent_with_outbox",
        interrupt_first_completion,
    )
    request = _lex_trigger_request(tmp_path)
    try:
        first = service.trigger_lex_pipeline(
            request,
            principal=principal,
            idempotency_key="lex-trigger-recovery-01",
            actor_principal_type="user",
        )
        replay = service.trigger_lex_pipeline(
            request,
            principal=principal,
            idempotency_key="lex-trigger-recovery-01",
            actor_principal_type="user",
        )
        job = store.get_job(first.job_id)
        assert job is not None
        assert store.get_job_created_outbox_event(first.job_id) is not None
        store._reconcile_control_job_creation_envelope(  # noqa: SLF001
            job,
            expected_actor_issuer_sha256=principal.actor_issuer_sha256,
        )
        assert first.status == replay.status == "accepted"
        assert replay.job_id == first.job_id
        assert replay.pipeline_id == first.pipeline_id
        assert enqueue_calls == [first.job_id]
        assert completion_calls == 2
    finally:
        service.close()


def test_lex_trigger_parallel_retry_and_issuer_scope_isolation(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    service = _build_control_service(tmp_path)
    claims = _fixture_claims()
    principal = RuntimePrincipal.from_user_claims(claims)
    original_enqueue = service._enqueue_job  # noqa: SLF001
    enqueue_calls: list[str] = []

    def track_enqueue(**kwargs):
        enqueue_calls.append(kwargs["job_id"])
        return original_enqueue(**kwargs)

    monkeypatch.setattr(service, "_enqueue_job", track_enqueue)
    request = _lex_trigger_request(tmp_path)
    start = Barrier(2)

    def trigger_once():
        start.wait(timeout=20)
        try:
            return service.trigger_lex_pipeline(
                request,
                principal=principal,
                idempotency_key="lex-trigger-parallel-01",
                actor_principal_type="user",
            )
        except RuntimeHTTPError as exc:
            return exc

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = tuple(executor.map(lambda _index: trigger_once(), range(2)))
        accepted = [item for item in outcomes if not isinstance(item, RuntimeHTTPError)]
        assert accepted
        assert all(item.job_id == accepted[0].job_id for item in accepted)
        assert len(enqueue_calls) == 1

        replay = service.trigger_lex_pipeline(
            request,
            principal=principal,
            idempotency_key="lex-trigger-parallel-01",
            actor_principal_type="user",
        )
        assert replay.job_id == accepted[0].job_id
        second_issuer = RuntimePrincipal.from_user_claims(
            claims.model_copy(update={"iss": "https://second-idp.example/realm/polisyos"})
        )
        isolated = service.trigger_lex_pipeline(
            request,
            principal=second_issuer,
            idempotency_key="lex-trigger-parallel-01",
            actor_principal_type="user",
        )
        assert isolated.job_id != replay.job_id
        assert len(enqueue_calls) == 2
    finally:
        service.close()
