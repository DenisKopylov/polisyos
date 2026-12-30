from __future__ import annotations

import asyncio
import hashlib
import json
import os
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.contracts.control import NaturalLanguageRunRequest
from polisyos.core.security.identity import PolicyOSRole
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.services.control import run_lifecycle
from polisyos.runtime.http.services.control.nl_fixture_bridge import LocalNLFixtureIssuer
from polisyos.runtime.http.services.control.nl_local_dispatch import (
    _FIXTURE_API_KEY,
    local_nl_gateway_config_for_profile,
)
from polisyos.runtime.http.services.control_plane_store import (
    ControlPlaneStore,
    _pre_admission_attempt_id,
)
from polisyos.runtime.quality import diagnostic_events
from polisyos.scientist.orchestration.engine.budget import BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
from polisyos.scientist.orchestration.llm.profiles.models import ModelProfile
from polisyos.scientist.orchestration.llm.profiles.registry import ModelProfileRegistry
from polisyos.scientist.orchestration.llm.provider_verification import run_provider_preflight
from tests._helpers.runtime_http import (
    build_runtime_api_env_with_fixture_catalog,
    close_runtime_api_env,
)
from tests.unit.runtime.http.test_control_api import _secure_control_client
from tests.unit.scientist.orchestration.llm import (
    test_provider_verification as provider_verification_tests,
)

prepared_preflight_gateway = provider_verification_tests.prepared_preflight_gateway

PRODUCT_ROOT = Path(__file__).resolve().parents[4]
REPORTED_USAGE = {"prompt_tokens": 2, "completion_tokens": 1, "cost_usd": 0.0015}


def _build_admission_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    return build_runtime_api_env_with_fixture_catalog(
        tmp_path,
        app_kwargs={"repo_root": PRODUCT_ROOT},
        include_test_client=False,
        monkeypatch=monkeypatch,
    )


def _install_local_preflight_owner(service: object, *, model_id: str, question: str) -> None:
    """Register a dev-only loopback fixture and trap any unexpected dispatch."""
    profile_id = "r3_local_gateway"
    base_url = os.environ["POLISYOS_LLM_GATEWAY_BASE_URL"]
    profile = ModelProfile(
        profile_id=profile_id,
        display_name="R3 local gateway",
        provider="controlled_local_gateway",
        model_id=model_id,
        base_url=base_url,
        capabilities=["chat"],
    )
    registry = ModelProfileRegistry()
    registry.register(profile)
    environment = {
        "POLISYOS_LLM_SIMULATION_MODE": "0",
        "POLISYOS_LLM_GATEWAY_BASE_URL": base_url,
        "POLISYOS_LLM_GATEWAY_API_KEY": _FIXTURE_API_KEY,
        "POLISYOS_LLM_GATEWAY_MAX_RETRIES": "0",
        "POLISYOS_LLM_FALLBACK_URLS": "",
    }
    config = local_nl_gateway_config_for_profile(
        registry=registry,
        profile_id=profile_id,
        gateway_environment=environment,
        max_timeout_s=30,
    )

    def _refuse_worker_dispatch(*_args: object) -> object:
        raise AssertionError("r3_preflight_only_fixture_reached_worker")

    service._registry_providers = replace(service._registry_providers, model_profiles=registry)
    service._local_nl_fixture = LocalNLFixtureIssuer(
        profile_id=profile_id,
        model_id=model_id,
        endpoint=base_url,
        config=config,
        questions=(question,),
        issue=_refuse_worker_dispatch,
    )


@pytest.mark.parametrize(
    ("selected", "code"),
    [
        pytest.param(False, "llm_profile_selection_required", id="missing-profile"),
        pytest.param(
            True, "llm_profile_dispatch_admission_not_established", id="dev-fixture-not-research"
        ),
    ],
)
def test_research_nl_refuses_before_provider_preflight_without_operation_permission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    selected: bool,
    code: str,
) -> None:
    """Keep governed spend and operation authorization ahead of any provider work."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "control.sqlite3"))
    monkeypatch.delenv("POLISYOS_LLM_SIMULATION_MODE", raising=False)
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_BASE_URL", "http://127.0.0.1:1/v1")
    calls: list[dict[str, object]] = []

    async def _unexpected_preflight(**kwargs: object) -> object:
        calls.append(dict(kwargs))
        raise AssertionError("profileless_request_reached_provider_preflight")

    monkeypatch.setattr(run_lifecycle, "run_provider_preflight", _unexpected_preflight)
    env = _build_admission_env(tmp_path, monkeypatch)
    client, _cell_id, headers = _secure_control_client(
        env,
        role=PolicyOSRole.ADMIN,
        case_id="r3-missing-model-profile",
    )
    idempotency_headers = {**headers, "Idempotency-Key": "r3-missing-profile"}
    body = NaturalLanguageRunRequest(
        request="Measure the bounded cost of a local policy analysis.",
        llm_profile_ids=["r3_local_gateway"] if selected else None,
        execution_profile="research",
        llm_models=["gpt-4o"],
        max_iterations=1,
    ).model_dump(mode="json", exclude_unset=True)
    try:
        with client:
            if selected:
                _install_local_preflight_owner(
                    client.app.state._control_service, model_id="gpt-4o", question=body["request"]
                )
            refused = client.post(
                "/api/v1/control/runs/nl",
                headers=idempotency_headers,
                json=body,
            )
            assert refused.status_code == 422, refused.text
            assert refused.json()["code"] == code
            assert refused.headers.get("X-Control-Pre-Admission-Outcome") == "not_created"
            assert calls == []
            by_key = client.get(
                "/api/v1/control/admission-attempts/by-idempotency-key",
                headers=idempotency_headers,
            )
            assert by_key.status_code == 404, by_key.text
            assert by_key.headers["cache-control"] == "no-store"
    finally:
        close_runtime_api_env(env)


@pytest.fixture
def lower_pre_admission_owner(tmp_path: Path, prepared_preflight_gateway):
    """Open independent runtime and producer owners in a disposable local scope."""
    _module, kwargs, state, ledger_path, binding = prepared_preflight_gateway
    sqlite_path = tmp_path / "r3-attempts.sqlite3"
    actor = "r3-local-actor"
    key_digest = hashlib.sha256(b"r3-scoped-attempt").hexdigest()
    attempt_id = _pre_admission_attempt_id(binding.tenant_id, binding.cell_id, actor, key_digest)
    attempt_args = {
        "attempt_id": attempt_id,
        "request_id": "r3-attempt-request",
        "run_id": binding.run_id,
        "candidate_job_id": binding.control_job_id,
        "effective_execution_profile": binding.profile_id,
        "intent_binding": {
            "schema_version": "polisyos.runtime.control_pre_admission_intent.v1",
            "request_content_sha256": "sha256:"
            + hashlib.sha256(b"r3-local-test-input").hexdigest(),
            "actor_subject": actor,
            "tenant_id": binding.tenant_id,
            "cell_id": binding.cell_id,
            "effective_execution_profile": binding.profile_id,
            "authorization_permission": "runs.launch",
            "authorization_resource_sha256": "sha256:" + hashlib.sha256(b"r3-resource").hexdigest(),
        },
        "producer_run_binding": binding.model_dump(mode="json"),
        "idempotency_key_sha256": key_digest,
    }
    owner = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    reader = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    try:
        started, created = owner.start_pre_admission_attempt(**attempt_args)
        assert created and started.status == "started"
        yield (
            owner,
            reader,
            attempt_args,
            kwargs | {"pre_admission_attempt_id": attempt_id},
            state,
            ledger_path,
        )
    finally:
        reader.close()
        owner.close()


def _reopen_producer_ledger(path: Path) -> BudgetMiddleware:
    """Get evidence from the retained file in a new owner instance."""
    return BudgetMiddleware(BudgetState(), ledger=FileBudgetLedger(path))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("usage", "origin", "fault"),
    [
        pytest.param(REPORTED_USAGE, "reported", None, id="reported"),
        pytest.param(
            {"prompt_tokens": 2, "completion_tokens": 1}, "estimated", None, id="estimated"
        ),
        pytest.param(None, "unknown", None, id="unknown"),
        pytest.param(None, "unknown", "cancelled", id="cancel-after-unknown-cost"),
        pytest.param(REPORTED_USAGE, "reported", "cancelled", id="cancel-after-settlement"),
        pytest.param(REPORTED_USAGE, "reported", "failed", id="exception-after-settlement"),
        pytest.param(REPORTED_USAGE, "reported", "missing", id="remove-settlement-keep-report"),
        pytest.param(REPORTED_USAGE, "reported", "changed", id="change-report-keep-settlement"),
    ],
)
async def test_runtime_consumes_exact_loopback_preflight_settlement(
    lower_pre_admission_owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, usage, origin, fault
) -> None:
    """Exercise accounting and queue publication below the protected provider-dispatch gate."""
    owner, reader, attempt_args, gateway, state, ledger_path = lower_pre_admission_owner
    attempt_id = attempt_args["attempt_id"]
    binding = gateway["producer_run_binding"]
    state["usage"] = usage
    actual = BudgetMiddleware.settle_producer_event_safe
    lost_ack: list[str] = []

    def lose_first_ack(self: BudgetMiddleware, *args: Any, **kwargs: Any):
        durable = actual(self, *args, **kwargs)
        if not lost_ack:
            lost_ack.append(durable.event_id)
            raise OSError("Lost acknowledgement after local settlement write")
        return durable

    monkeypatch.setattr(BudgetMiddleware, "settle_producer_event_safe", lose_first_ack)
    report = await run_provider_preflight(**gateway)
    first = provider_verification_tests._prepared_preflight_event(report)
    assert report.producer_completion_observation == "complete"
    assert first["cost_origin"] == origin
    assert lost_ack == [first["event_id"]]
    expected_ids = {first["event_id"]}
    if fault is None and origin != "unknown":
        reused = provider_verification_tests._prepared_preflight_event(
            await run_provider_preflight(**gateway)
        )
        assert reused["event_kind"] == "reuse"
        assert reused["origin_event_id"] == first["event_id"]
        assert reused["amount"] == "0"
        expected_ids.add(reused["event_id"])
    assert len(state["bodies"]) == 1

    reopened = _reopen_producer_ledger(ledger_path)
    persisted = {row.event_id: row for row in reopened.list_producer_events_for_run_safe(binding)}
    assert set(persisted) == expected_ids
    provider = persisted[first["event_id"]]
    assert provider.cost_origin == origin
    assert provider.status == ("unknown" if origin == "unknown" else "committed")
    assert (provider.amount is None) == (origin == "unknown")
    assert all(row.pre_admission_attempt_id == attempt_id for row in persisted.values())
    assert all(row.control_job_attempt is None for row in persisted.values())
    observation = {
        "attempt_id": attempt_id,
        "settlement_store": reopened,
        "producer_run_binding": binding,
    }

    if fault in {"cancelled", "failed"}:
        cause = asyncio.CancelledError() if fault == "cancelled" else RuntimeError("before enqueue")
        run_lifecycle._record_nl_preflight_failure(owner, **observation, exc=cause)
        expected_history = ["started", "settled", fault]
    elif fault in {"missing", "changed"}:
        if fault == "missing":
            # Preserve the original report and attempt while supplying no ledger record.
            observation["settlement_store"] = _reopen_producer_ledger(
                tmp_path / "no-settlement.json"
            )
            expected_ids = set()
        else:
            # Preserve the event name and ledger, changing only the payload identity.
            tiny = next(check for check in report.checks if check.name == "tiny_completion")
            altered = tiny.model_copy(
                update={
                    "details": tiny.details
                    | {"producer_event": first | {"payload_digest": "0" * 64}}
                }
            )
            report = report.model_copy(
                update={"checks": [altered if check is tiny else check for check in report.checks]}
            )
        with pytest.raises(RuntimeHTTPError) as refusal:
            run_lifecycle._observe_nl_preflight_report(owner, **observation, report=report)
        assert refusal.value.code == "control_pre_admission_attempt_unresolved"
        expected_history = ["started", "failed"]
    else:
        assert (
            run_lifecycle._observe_nl_preflight_report(owner, **observation, report=report) is False
        )
        owner.create_job(
            job_id=binding.control_job_id,
            kind="natural_language_run",
            run_id=binding.run_id,
            pipeline_id=None,
            requested_execution_profile="research",
            effective_execution_profile="research",
            policy_flags={},
            capability_manifest_ref=None,
            payload_ref=None,
            submitted_by=attempt_args["intent_binding"]["actor_subject"],
            pre_admission_attempt_id=attempt_id,
            pre_admission_outcome="admitted",
        )
        expected_history = ["started", "settled", "admitted"]

    retained = reader.get_pre_admission_attempt(attempt_id)
    assert retained is not None
    assert [event.event_type for event in retained.history] == expected_history
    assert retained.status == expected_history[-1]
    assert retained.producer_event_observation == (
        "unavailable" if fault in {"missing", "changed"} else "complete"
    )
    assert set(retained.producer_event_ids) == expected_ids
    assert (reader.get_job(binding.control_job_id) is not None) == (fault is None)
    replay, created = reader.start_pre_admission_attempt(**attempt_args)
    assert not created
    assert replay.history == retained.history


@pytest.mark.parametrize("registry_case", ["missing", "incomplete", "snapshot"])
def test_preflight_diagnostic_registry_is_validated_before_dispatch(
    lower_pre_admission_owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, registry_case: str
) -> None:
    owner, reader, attempt_args, _gateway, state, _ledger_path = lower_pre_admission_owner
    attempt_id = attempt_args["attempt_id"]
    path = tmp_path / "diagnostic_event_types.toml"
    if registry_case != "missing":
        source = diagnostic_events.default_diagnostic_event_type_registry_path().read_text(
            encoding="utf-8"
        )
        if registry_case == "incomplete":
            changed = source.replace(
                'name = "polisyos.runtime.diagnostic.cas_write.v1"',
                'name = "polisyos.runtime.diagnostic.other_cas_write.v1"',
                1,
            )
            assert changed != source
            source = changed
        path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(
        diagnostic_events, "default_diagnostic_event_type_registry_path", lambda: path
    )
    if registry_case == "snapshot":
        snapshot = run_lifecycle._load_nl_preflight_diagnostic_registry(
            owner, attempt_id=attempt_id
        )
        path.unlink()
        assert "polisyos.runtime.diagnostic.cas_write.v1" in snapshot.event_types
        assert "polisyos.runtime.diagnostic.phase_transition.v1" in snapshot.event_types
        retained = reader.get_pre_admission_attempt(attempt_id)
        assert retained is not None and retained.status == "started"
    else:
        with pytest.raises(RuntimeHTTPError) as refused:
            run_lifecycle._load_nl_preflight_diagnostic_registry(owner, attempt_id=attempt_id)
        assert refused.value.status_code == 503
        assert refused.value.code == "runtime_diagnostic_registry_unavailable"
        retained = reader.get_pre_admission_attempt(attempt_id)
        assert retained is not None
        assert [event.event_type for event in retained.history] == ["started", "refused"]
        assert retained.producer_event_ids == ()
        assert retained.producer_event_observation == "no_call"
        assert retained.producer_no_call_reason == "provider_preflight_not_started"
    assert state["catalog_reads"] == state["bodies"] == []


@pytest.mark.asyncio
async def test_pending_and_out_of_scope_events_do_not_settle_an_admission(
    lower_pre_admission_owner,
) -> None:
    owner, reader, attempt_args, gateway, state, ledger_path = lower_pre_admission_owner
    attempt_id = attempt_args["attempt_id"]
    binding = gateway["producer_run_binding"]
    # Run a different admission attempt for the same run through the physical gateway.
    other = await run_provider_preflight(**(gateway | {"pre_admission_attempt_id": "b" * 32}))
    assert other.producer_completion_observation == "complete"
    reopened = _reopen_producer_ledger(ledger_path)
    options = {
        "key": f"nl-run:{binding.run_id}",
        "model": "gpt-4o",
        "provider": gateway["provider"],
    }
    # A later worker event is real ledger evidence but does not belong to this admission.
    with reopened.producer_run_binding_scope(binding, control_job_attempt=1):
        worker = reopened.begin_producer_event_safe("r3-worker", "c" * 64, **options)
        reopened.settle_producer_event_safe(
            worker.event_id,
            worker.request_digest,
            "d" * 64,
            amount=Decimal("0.001"),
            cost_origin="reported",
            **options,
        )
    assert (
        run_lifecycle._pre_admission_producer_records(reopened, binding, attempt_id=attempt_id)
        == ()
    )

    state["wait_for_response"] = True
    state["entered"].clear()
    running = asyncio.create_task(run_provider_preflight(**gateway))
    try:
        await asyncio.wait_for(state["entered"].wait(), timeout=3)
        pending = run_lifecycle._pre_admission_producer_records(
            reopened, binding, attempt_id=attempt_id
        )
        assert pending is not None and len(pending) == 1
        assert pending[0].status == "pending"
        running.cancel()
        with pytest.raises(asyncio.CancelledError) as interruption:
            await running
        run_lifecycle._record_nl_preflight_failure(
            owner,
            attempt_id=attempt_id,
            exc=interruption.value,
            settlement_store=reopened,
            producer_run_binding=binding,
        )
        cancelled = reader.get_pre_admission_attempt(attempt_id)
        assert cancelled is not None
        assert [event.event_type for event in cancelled.history] == ["started", "cancelled"]
        assert cancelled.producer_event_observation == "unavailable"
        assert cancelled.producer_event_ids == (pending[0].event_id,)
        assert reader.get_job(binding.control_job_id) is None
    finally:
        state["release"].set()
        if not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)

    async def reopen_after_reply():
        while True:
            records = run_lifecycle._pre_admission_producer_records(
                reopened, binding, attempt_id=attempt_id
            )
            if records and records[0].status == "committed":
                return records[0]
            await asyncio.sleep(0.01)

    settled = await asyncio.wait_for(reopen_after_reply(), timeout=3)
    assert settled.event_id == pending[0].event_id
    assert reader.get_pre_admission_attempt(attempt_id) == cancelled


def test_nl_route_owner_preempts_generic_x_idempotency_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Route-key replay is owner-bound, audited, and still subject to rate limits."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_RUNTIME_WRITE_RATE_LIMIT", "4")
    monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "default-dev.sqlite3"))

    def _unexpected_preflight(**_kwargs: object) -> object:
        raise AssertionError("default dev must not run research provider preflight")

    monkeypatch.setattr(run_lifecycle, "run_provider_preflight", _unexpected_preflight)
    monkeypatch.setattr(
        diagnostic_events,
        "default_diagnostic_event_type_registry_path",
        lambda: tmp_path / "missing-in-dev.toml",
    )
    env = _build_admission_env(tmp_path, monkeypatch)
    cas_root = env["cas_root"]
    assert isinstance(cas_root, Path)
    client, _cell_id, auth_headers = _secure_control_client(
        env, role=PolicyOSRole.ADMIN, case_id="r216-default-dev"
    )
    request_json = NaturalLanguageRunRequest(
        request="Assess a bounded policy option under the default profile.",
        llm_models=["gpt-4o"],
        max_iterations=1,
        policy_flags={"allow_mock_fallback": False},
    ).model_dump(mode="json", exclude_unset=True)
    generic_key = "r219-generic-cache-sentinel"
    headers = {
        **auth_headers,
        "Idempotency-Key": "r216-default-dev-stable-replay-key",
        "X-Idempotency-Key": generic_key,
    }
    try:
        with client:
            first = client.post("/api/v1/control/runs/nl", headers=headers, json=request_json)
            assert first.status_code == 200, first.text
            payload = first.json()
            assert payload["status"] == "accepted"
            assert payload["effective_execution_profile"] == "dev"
            attempt_id = first.headers.get("X-Control-Admission-Attempt-ID")
            assert attempt_id and len(attempt_id) == 32

            service = client.app.state._control_service
            attempt = service._control_store.get_pre_admission_attempt(attempt_id)
            assert attempt is not None
            assert attempt.effective_execution_profile == "dev"
            assert attempt.run_id == payload["run_id"]
            assert attempt.job_id == payload["job_id"]
            assert [event.event_type for event in attempt.history] == ["started", "admitted"]
            assert all(
                event.producer_event_observation == "not_applicable"
                and not event.producer_event_ids
                for event in attempt.history
            )
            binding = attempt.producer_run_binding
            assert binding is not None
            assert binding["run_id"] == payload["run_id"]
            assert binding["control_job_id"] == payload["job_id"]
            assert binding["profile_id"] == "dev"
            assert binding["tenant_id"] == attempt.intent_binding["tenant_id"]
            assert binding["cell_id"] == attempt.intent_binding["cell_id"]

            replay = client.post("/api/v1/control/runs/nl", headers=headers, json=request_json)
            assert replay.status_code == 200, replay.text
            assert replay.json()["job_id"] == payload["job_id"]
            assert replay.headers.get("X-Control-Admission-Attempt-ID") == attempt_id
            assert replay.headers.get("X-Idempotent-Replay") is None
            by_key = client.get(
                "/api/v1/control/admission-attempts/by-idempotency-key",
                headers=headers,
            )
            assert by_key.status_code == 200, by_key.text
            assert by_key.headers["cache-control"] == "no-store"
            recovered = by_key.json()
            assert recovered["attempt_id"] == attempt_id
            assert recovered["effective_execution_profile"] == "dev"
            assert recovered["status"] == "admitted"
            assert recovered["owner_binding"] == {
                "purpose": "control.nl_pre_admission.v1",
                "scope_kind": "route",
                "scope_id": "control.runs.nl",
                "tenant_id": attempt.tenant_id,
                "cell_id": attempt.cell_id,
                "actor_subject_sha256": hashlib.sha256(
                    str(attempt.actor_subject).encode("utf-8")
                ).hexdigest(),
                "run_id": attempt.run_id,
                "intent_id": attempt.attempt_id,
                "body_sha256": attempt.intent_sha256,
                "request_content_sha256": attempt.intent_binding["request_content_sha256"],
                "effective_execution_profile": "dev",
            }

            second_key_headers = {
                **auth_headers,
                "Idempotency-Key": "r219-distinct-route-key",
                "X-Idempotency-Key": generic_key,
            }
            second = client.post(
                "/api/v1/control/runs/nl", headers=second_key_headers, json=request_json
            )
            assert second.status_code == 200, second.text
            second_payload = second.json()
            second_attempt_id = second.headers.get("X-Control-Admission-Attempt-ID")
            assert second_attempt_id and second_attempt_id != attempt_id
            assert second_payload["job_id"] != payload["job_id"]
            assert second.headers.get("X-Idempotent-Replay") is None
            second_by_key = client.get(
                "/api/v1/control/admission-attempts/by-idempotency-key",
                headers=second_key_headers,
            )
            assert second_by_key.status_code == 200, second_by_key.text
            assert second_by_key.headers["cache-control"] == "no-store"
            assert second_by_key.json()["attempt_id"] == second_attempt_id

            missing_route_key = {**auth_headers, "X-Idempotency-Key": generic_key}
            missing = client.post(
                "/api/v1/control/runs/nl", headers=missing_route_key, json=request_json
            )
            assert missing.status_code == 422, missing.text
            assert missing.headers.get("X-Control-Admission-Attempt-ID") is None
            assert missing.headers.get("X-Control-Pre-Admission-Outcome") == "not_created"
            assert missing.headers.get("X-Idempotent-Replay") is None

            rate_headers = {
                **auth_headers,
                "Idempotency-Key": "r219-rate-limited-route-key",
                "X-Idempotency-Key": generic_key,
            }
            limited = client.post(
                "/api/v1/control/runs/nl", headers=rate_headers, json=request_json
            )
            assert limited.status_code == 429, limited.text
            assert limited.json()["code"] == "rate_limit_exceeded"
            assert limited.headers.get("X-Control-Admission-Attempt-ID") is None
            limited_lookup = client.get(
                "/api/v1/control/admission-attempts/by-idempotency-key",
                headers=rate_headers,
            )
            assert limited_lookup.status_code == 404, limited_lookup.text
            assert limited_lookup.headers["cache-control"] == "no-store"

            audit_path = cas_root / "runtime" / "audit" / "mutations.jsonl"
            audit_rows = [
                json.loads(line)
                for line in audit_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            nl_rows = [row for row in audit_rows if row["endpoint"] == "/api/v1/control/runs/nl"]
            assert len(nl_rows) == 4
            assert all(row["idempotency_key"] == generic_key for row in nl_rows)
            assert all(
                isinstance(row["request_hash"], str) and len(row["request_hash"]) == 64
                for row in nl_rows
            )
            assert service._control_store.get_job(payload["job_id"]) is not None
            assert service._control_store.get_job(second_payload["job_id"]) is not None
    finally:
        close_runtime_api_env(env)


@pytest.mark.parametrize(
    ("body", "send_key"),
    [
        (
            {"request": "unknown profile is malformed", "execution_profile": "future-profile"},
            True,
        ),
        ({"request": "missing stable identity", "llm_models": ["gpt-4o"]}, False),
    ],
    ids=("malformed-profile-not-defaulted", "missing-idempotency-key-refused"),
)
def test_nl_pre_admission_4xx_marks_noncreated_attempt_and_404_is_uncached(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: dict[str, Any],
    send_key: bool,
) -> None:
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    env = _build_admission_env(tmp_path, monkeypatch)
    client, _cell_id, auth_headers = _secure_control_client(
        env, role=PolicyOSRole.ADMIN, case_id="r216-not-created"
    )
    key = "r216-known-no-attempt-key"
    headers = {**auth_headers, **({"Idempotency-Key": key} if send_key else {})}
    try:
        with client:
            response = client.post("/api/v1/control/runs/nl", headers=headers, json=body)
            assert response.status_code == 422, response.text
            assert response.headers.get("X-Control-Admission-Attempt-ID") is None
            assert response.headers.get("X-Control-Pre-Admission-Outcome") == "not_created"
            if send_key:
                not_found = client.get(
                    "/api/v1/control/admission-attempts/by-idempotency-key",
                    headers=headers,
                )
                assert not_found.status_code == 404, not_found.text
                assert not_found.headers["cache-control"] == "no-store"
    finally:
        close_runtime_api_env(env)
