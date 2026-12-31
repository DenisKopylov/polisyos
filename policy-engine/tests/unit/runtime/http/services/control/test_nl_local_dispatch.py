"""Bounded local NL dispatch admission owns one exact synthetic fixture call."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from polisyos.common.producer_request import (
    ProducerRequestBinding,
    issue_producer_request_args,
    read_producer_payload,
)
from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.llm import LLMSettlementOwnershipError
from polisyos.runtime.http.services.control.nl_local_dispatch import (
    LocalNLAuthenticatedJob,
    LocalNLFixtureOperationPermission,
    LocalNLFixtureScope,
    LocalNLPreparedOperation,
    _CompilerKind,
    _N4Kind,
    build_local_nl_dispatch_admission,
    local_nl_gateway_config_for_profile,
    local_nl_result_schema_sha256,
    local_nl_tools_sha256,
)
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
from polisyos.scientist.orchestration.llm.fallback_router import GatewayDispatch
from polisyos.scientist.orchestration.llm.prepared_request import freeze_wire_object
from polisyos.scientist.orchestration.llm.profiles.models import ModelProfile
from polisyos.scientist.orchestration.llm.profiles.registry import ModelProfileRegistry
from tests._helpers.controlled_candidate_profile import ControlledCandidateGateway


def _prefixed_digest(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _environment_and_registry(
    base_url: str,
) -> tuple[ModelProfileRegistry, ModelProfile]:
    registry = ModelProfileRegistry()
    profile = ModelProfile(
        profile_id="local_nl_fixture",
        display_name="Local NL fixture",
        provider="controlled_local_gateway",
        model_id="fixture-model-v1",
        base_url=base_url,
        capabilities=["chat", "tool_calling"],
    )
    registry.register(profile)
    return registry, profile


def _scope(
    *,
    profile: ModelProfile,
    operation: LocalNLFixtureOperationPermission,
    fixture_id: str = "fixture-policy-01",
) -> LocalNLFixtureScope:
    from polisyos.runtime.http.services.control.selected_llm_profile import (
        selected_llm_profile_from_model,
    )

    selected = selected_llm_profile_from_model(profile)
    return LocalNLFixtureScope(
        fixture_id=fixture_id,
        case_id="case-01",
        tenant_id="tenant-01",
        cell_id="cell-01",
        authenticated_job_id="job-01",
        run_id="run-01",
        actor_id="actor-01",
        role="policy_designer",
        profile_id=profile.profile_id,
        profile_fingerprint=selected.profile_fingerprint,
        endpoint_fingerprint=selected.endpoint_fingerprint,
        selection_fingerprint=selected.selection_fingerprint,
        model_id=profile.model_id,
        endpoint=profile.base_url,
        budget_key="nl-run:run-01",
        shared_cap_usd=Decimal("0.50"),
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
        operations=(operation,),
    )


def _ledger(tmp_path, budget_key: str) -> FileBudgetLedger:
    ledger = FileBudgetLedger(tmp_path / "budget.json")
    ledger.load_or_bootstrap(
        BudgetState(limits={budget_key: BudgetLimit(key=budget_key, max_usd=Decimal("0.50"))})
    )
    return ledger


def _authenticated_job(scope: LocalNLFixtureScope) -> LocalNLAuthenticatedJob:
    return LocalNLAuthenticatedJob(
        tenant_id=scope.tenant_id,
        cell_id=scope.cell_id,
        job_id=scope.authenticated_job_id,
        run_id=scope.run_id,
        actor_id=scope.actor_id,
        role=scope.role,
    )


def _compiler_request() -> tuple[bytes, bytes]:
    user_input = b"Synthetic local fixture: compare two bounded policy options."
    tool = {
        "type": "function",
        "function": {
            "name": "emit_design_problem",
            "description": "Return a candidate design problem.",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title"],
                "properties": {"title": {"type": "string"}},
            },
        },
    }
    body: dict[str, object] = {
        "model": "fixture-model-v1",
        "messages": [{"role": "user", "content": user_input.decode()}],
        "max_tokens": 96,
        "temperature": 0.0,
        "tools": [tool],
        "tool_choice": {"type": "function", "function": {"name": "emit_design_problem"}},
    }
    return user_input, freeze_wire_object(body)


def _compiler_grant(raw_input: bytes, wire: bytes) -> LocalNLFixtureOperationPermission:
    return LocalNLFixtureOperationPermission(
        operation_id="compile-01",
        operation_kind=_CompilerKind,
        raw_input_sha256=_prefixed_digest(raw_input),
        wire_payload_sha256=_prefixed_digest(wire),
        result_schema_sha256=local_nl_result_schema_sha256(_CompilerKind, wire),
        tools_sha256=local_nl_tools_sha256(wire),
        max_request_usd=Decimal("0.10"),
        max_completion_tokens=96,
        max_timeout_s=20,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )


def _seal_producer_payload(payload: dict[str, object]) -> dict[str, object]:
    metadata = payload.get("metadata")
    assert isinstance(metadata, dict)
    context = metadata["polisyos_producer_request"]
    assert isinstance(context, dict)
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    sealed_context = {**context, "payload_sha256": hashlib.sha256(encoded).hexdigest()}
    return {
        **payload,
        "metadata": {**metadata, "polisyos_producer_request": sealed_context},
    }


def _n4_request() -> tuple[
    bytes,
    bytes,
    ProducerRequestBinding,
    dict[str, object],
]:
    raw_input = b"Synthetic N4 draft input for one local candidate stage."
    model_id = "fixture-model-v1"
    binding = ProducerRequestBinding(
        subject_ref=_prefixed_digest(b"synthetic N4 subject"),
        model_id=model_id,
        producer_id="scientist.n4",
    )
    prepared: dict[str, object] = {
        "model": model_id,
        "messages": [{"role": "user", "content": raw_input.decode()}],
        "max_tokens": 48,
        "temperature": 0.0,
    }
    issued = issue_producer_request_args(
        binding,
        stage="draft",
        instance="draft",
        attempt=0,
        source=prepared,
        prepared=prepared,
        preparation={"kind": "identity"},
    )
    body = _seal_producer_payload(issued)
    context = read_producer_payload(body)
    return raw_input, freeze_wire_object(body), binding, context


def _n4_grant(
    raw_input: bytes,
    wire: bytes,
    binding: ProducerRequestBinding,
    context: dict[str, object],
) -> LocalNLFixtureOperationPermission:
    return LocalNLFixtureOperationPermission(
        operation_id="n4-draft-01",
        operation_kind=_N4Kind,
        stage="draft",
        raw_input_sha256=_prefixed_digest(raw_input),
        wire_payload_sha256=_prefixed_digest(wire),
        result_schema_sha256=local_nl_result_schema_sha256(_N4Kind, wire, n4_binding=binding),
        tools_sha256=None,
        max_request_usd=Decimal("0.10"),
        max_completion_tokens=48,
        max_timeout_s=20,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        n4_subject_ref=binding.subject_ref,
        n4_source_input_sha256=context["source_input_sha256"],
        n4_prepared_input_sha256=context["prepared_input_sha256"],
        n4_context_id=context["context_id"],
        n4_instance=context["instance"],
        n4_attempt=context["attempt"],
    )


def test_compiler_admission_binds_exact_loopback_request_and_one_use_fence(
    tmp_path,
) -> None:
    with ControlledCandidateGateway() as gateway:
        environment = gateway.environment()
        registry, profile = _environment_and_registry(gateway.base_url)
        config = local_nl_gateway_config_for_profile(
            registry=registry,
            profile_id=profile.profile_id,
            gateway_environment=environment,
            max_timeout_s=20,
        )
        assert config.profile_registry is registry
        assert config.api_key == "sk-synthetic-local-fixture-key"
        assert config.fallback_urls == ()
        raw_input, wire = _compiler_request()
        grant = _compiler_grant(raw_input, wire)
        scope = _scope(profile=profile, operation=grant)
        cas = FileSystemCAS(tmp_path / "cas")
        ledger = _ledger(tmp_path, scope.budget_key)
        admission = build_local_nl_dispatch_admission(
            scope=scope,
            authenticated_job=_authenticated_job(scope),
            operation=LocalNLPreparedOperation(
                operation_id=grant.operation_id,
                operation_kind=grant.operation_kind,
                raw_input=raw_input,
                wire_payload=wire,
            ),
            registry=registry,
            gateway_environment=environment,
            cas=cas,
            ledger=ledger,
        )

    assert admission.gateway_config.base_url == gateway.base_url
    assert admission.gateway_config.api_key == "sk-synthetic-local-fixture-key"
    assert admission.gateway_config.max_retries == 0
    assert admission.gateway_config.fallback_urls == ()
    assert admission.gateway_config.cache_maxsize == 0
    assert admission.gateway_config.cache_ttl_s == 0
    assert not admission.gateway_config.enable_prompt_sanitizer
    assert not admission.gateway_config.capture_prompt
    assert admission.producer_operation_binding.input_sha256 == grant.wire_payload_sha256
    assert str(admission.producer_operation_binding.result_schema_ref.artifact_id) == (
        grant.result_schema_sha256
    )
    assert set(admission.owner_context()) == {
        "producer_operation_binding",
        "route_budgets",
        "dispatch_admission",
    }

    dispatch = GatewayDispatch(
        url=scope.endpoint,
        provider="controlled_local_gateway",
        model=scope.model_id,
        primary=True,
        timeout_s=5.0,
        requires_tools=True,
        requires_response_format=False,
        attempt_id="1" * 32,
        payload_sha256=grant.wire_payload_sha256.removeprefix("sha256:"),
        request_size_bytes=len(wire),
        max_completion_tokens=grant.max_completion_tokens,
        operation_binding=admission.producer_operation_binding,
        estimated_prompt_tokens=20,
        tools_sha256=grant.tools_sha256,
    )
    with admission.dispatch_admission(dispatch):
        pass
    with pytest.raises(LLMSettlementOwnershipError, match="nl_local_fixture_dispatch_replayed"):
        admission.dispatch_admission(dispatch)
    second_ledger = FileBudgetLedger(tmp_path / "budget.json")
    with pytest.raises(LLMSettlementOwnershipError, match="nl_local_fixture_operation_replayed"):
        build_local_nl_dispatch_admission(
            scope=scope,
            authenticated_job=_authenticated_job(scope),
            operation=LocalNLPreparedOperation(
                operation_id=grant.operation_id,
                operation_kind=grant.operation_kind,
                raw_input=raw_input,
                wire_payload=wire,
            ),
            registry=registry,
            gateway_environment=environment,
            cas=cas,
            ledger=second_ledger,
        )


def test_n4_admission_binds_real_producer_context_and_stage_schema(tmp_path) -> None:
    with ControlledCandidateGateway() as gateway:
        environment = gateway.environment()
        registry, profile = _environment_and_registry(gateway.base_url)
        raw_input, wire, producer_binding, context = _n4_request()
        grant = _n4_grant(raw_input, wire, producer_binding, context)
        scope = _scope(profile=profile, operation=grant, fixture_id="n4-fixture-01")
        admission = build_local_nl_dispatch_admission(
            scope=scope,
            authenticated_job=_authenticated_job(scope),
            operation=LocalNLPreparedOperation(
                operation_id=grant.operation_id,
                operation_kind=grant.operation_kind,
                raw_input=raw_input,
                wire_payload=wire,
                n4_binding=producer_binding,
            ),
            registry=registry,
            gateway_environment=environment,
            cas=FileSystemCAS(tmp_path / "cas"),
            ledger=_ledger(tmp_path, scope.budget_key),
        )

    assert admission.producer_operation_binding.operation_ref.kind == _N4Kind
    assert admission.producer_operation_binding.input_sha256 == grant.wire_payload_sha256
    assert admission.producer_operation_binding.result_schema_ref.kind == (
        "runtime.nl.local_fixture.result_schema.v1"
    )
    assert str(admission.producer_operation_binding.result_schema_ref.artifact_id) == (
        grant.result_schema_sha256
    )

    from polisyos.runtime.http.services.control.nl_fixture_bridge import _with_current_simulation

    current = True
    writes: list[bytes] = []

    def recheck() -> None:
        if not current:
            raise ValueError("nl_physical_budget_scope_replay_invalid")

    recheck()
    guarded = _with_current_simulation(admission, recheck)
    dispatch = GatewayDispatch(
        url=scope.endpoint,
        provider="controlled_local_gateway",
        model=scope.model_id,
        primary=True,
        timeout_s=5.0,
        requires_tools=False,
        requires_response_format=False,
        attempt_id="1" * 32,
        payload_sha256=grant.wire_payload_sha256.removeprefix("sha256:"),
        request_size_bytes=len(wire),
        max_completion_tokens=grant.max_completion_tokens,
        operation_binding=admission.producer_operation_binding,
        estimated_prompt_tokens=20,
        tools_sha256=grant.tools_sha256,
    )
    body_write = guarded.dispatch_admission(dispatch)
    current = False
    with (
        pytest.raises(LLMSettlementOwnershipError, match="simulation_expired"),
        body_write,
    ):
        writes.append(wire)
    assert not writes
    current = True
    with (
        pytest.raises(LLMSettlementOwnershipError, match="dispatch_replayed"),
        guarded.dispatch_admission(dispatch),
    ):
        writes.append(wire)
    assert not writes


def test_local_admission_refuses_unapproved_input_and_external_environment(tmp_path) -> None:
    with ControlledCandidateGateway() as gateway:
        environment = gateway.environment()
        registry, profile = _environment_and_registry(gateway.base_url)
        raw_input, wire = _compiler_request()
        grant = _compiler_grant(raw_input, wire)
        scope = _scope(profile=profile, operation=grant)
        unapproved = LocalNLPreparedOperation(
            operation_id=grant.operation_id,
            operation_kind=grant.operation_kind,
            raw_input=b"unapproved user input",
            wire_payload=wire,
        )
        with pytest.raises(
            LLMSettlementOwnershipError, match="nl_local_fixture_prepared_request_mismatch"
        ):
            build_local_nl_dispatch_admission(
                scope=scope,
                authenticated_job=_authenticated_job(scope),
                operation=unapproved,
                registry=registry,
                gateway_environment=environment,
                cas=FileSystemCAS(tmp_path / "cas"),
                ledger=_ledger(tmp_path, scope.budget_key),
            )

        external = {**environment, "POLISYOS_LLM_FALLBACK_URLS": "https://remote.example/v1"}
        with pytest.raises(
            LLMSettlementOwnershipError, match="nl_local_fixture_environment_not_isolated"
        ):
            build_local_nl_dispatch_admission(
                scope=scope,
                authenticated_job=_authenticated_job(scope),
                operation=LocalNLPreparedOperation(
                    operation_id=grant.operation_id,
                    operation_kind=grant.operation_kind,
                    raw_input=raw_input,
                    wire_payload=wire,
                ),
                registry=registry,
                gateway_environment=external,
                cas=FileSystemCAS(tmp_path / "cas"),
                ledger=_ledger(tmp_path, scope.budget_key),
            )


@pytest.mark.asyncio
async def test_local_simulation_rechecks_subject_and_current_worker_before_each_operation() -> None:
    """A new child operation cannot reuse a revoked lease or the parent subject."""
    from dataclasses import replace

    from polisyos.common.producer_request import (
        consume_producer_request_context,
        producer_request_scope,
    )
    from polisyos.runtime.http.services.control.nl_fixture_bridge import (
        LocalNLFixtureClient,
        LocalNLFixtureIssuer,
        LocalNLFixtureJob,
    )

    subject = _prefixed_digest(b"child")
    parent = _prefixed_digest(b"parent")
    root_profile = _prefixed_digest(b"root-profile")
    child_profile = _prefixed_digest(b"child-profile")
    admissions: list[str] = []
    lease_checks: list[bool] = []

    def observe_admission(job, operation, profile_content_hash, candidate_intent):
        assert job.job_id == "job-01"
        assert operation.n4_binding.subject_ref == subject
        if profile_content_hash != child_profile or candidate_intent is not None:
            raise LLMSettlementOwnershipError("simulation_profile_mismatch")
        admissions.append(operation.operation_id)
        # Stop at the genuine admission boundary. This control never sends data.
        raise LLMSettlementOwnershipError("observed_bound_operation")

    def require_current() -> None:
        lease_checks.append(True)
        if len(lease_checks) > 2:
            raise LLMSettlementOwnershipError("lease_no_longer_current")

    async def send(client: LocalNLFixtureClient, selected: str, prompt: str) -> None:
        binding = ProducerRequestBinding(selected, "fixture-model-v1", "scientist.n4")
        source = {"user": prompt, "max_tokens": 48, "temperature": 0.0}
        issued = issue_producer_request_args(
            binding,
            stage="draft",
            instance="draft_policy",
            attempt=0,
            source=source,
            prepared=source,
            preparation={"kind": "identity"},
        )
        context = consume_producer_request_context(issued, binding)
        with producer_request_scope(binding, context, issued):
            await client.generate(**issued)

    with ControlledCandidateGateway() as gateway:
        registry, profile = _environment_and_registry(gateway.base_url)
        config = local_nl_gateway_config_for_profile(
            registry=registry,
            profile_id=profile.profile_id,
            gateway_environment=gateway.environment(),
            max_timeout_s=20,
        )
        raw, wire = _compiler_request()
        scope = _scope(profile=profile, operation=_compiler_grant(raw, wire))
        issuer = LocalNLFixtureIssuer(
            profile_id=profile.profile_id,
            model_id=profile.model_id,
            endpoint=profile.base_url,
            config=config,
            questions=(raw.decode(),),
            issue=observe_admission,
            simulation_profile_hashes=(root_profile, child_profile),
        )
        client = LocalNLFixtureClient(
            job=LocalNLFixtureJob(issuer, _authenticated_job(scope), raw.decode()),
            config=config,
            profile={"profile_id": profile.profile_id, "model_id": profile.model_id},
            client_options={},
            compiler=False,
            n4_subject_ref=subject,
            require_current_simulation=require_current,
            simulation_profile_content_hash=child_profile,
        )
        with pytest.raises(LLMSettlementOwnershipError, match="subject_mismatch"):
            await send(client, parent, "Another subject")
        with pytest.raises(LLMSettlementOwnershipError, match="simulation_unbound"):
            await send(
                replace(client, require_current_simulation=None), subject, "No current owner"
            )
        with pytest.raises(LLMSettlementOwnershipError, match="simulation_unbound"):
            await send(
                replace(client, simulation_candidate_intent="authored_joint_components.v1"),
                subject,
                "Changed candidate intent",
            )
        with pytest.raises(LLMSettlementOwnershipError, match="simulation_profile_mismatch"):
            await send(
                replace(client, simulation_profile_content_hash=root_profile),
                subject,
                "Wrong selected profile",
            )
        with pytest.raises(LLMSettlementOwnershipError, match="observed_bound_operation"):
            await send(client, subject, "Initial child request")
        with pytest.raises(LLMSettlementOwnershipError, match="lease_no_longer_current"):
            await send(client, subject, "Later child request")
        assert len(admissions) == 1
        assert len(lease_checks) == 3
        assert not gateway.compiler_request_bodies()


def test_fixture_child_revision_rebinds_only_same_job_child_scope() -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    from polisyos.core.artifacts import ArtifactRef
    from polisyos.runtime.http.services.control.nl_fixture_bridge import (
        LocalNLFixtureClient,
        LocalNLFixtureIssuer,
        LocalNLFixtureJob,
        rebind_local_n4_fixture_child_client,
    )
    from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref
    from polisyos.runtime.quality.generation_cycle import GenerationCycleError, N4GenerationPort
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationChildSelectionV1,
        GenericCycleSimulationContextHandoffV1,
        GenericCycleSimulationProfileV1,
    )
    from tests._helpers.controlled_candidate_profile import _problem

    old_problem = _problem("n4_fixture_child_revision_old")
    revised_problem = old_problem.model_copy(
        update={
            "runtime_hints": {
                **old_problem.runtime_hints,
                "generation_cycle_revision": {"revision_strategy": "counterexample"},
            }
        }
    )
    old_subject = cycle_job_design_problem_ref(old_problem)
    revised_subject = cycle_job_design_problem_ref(revised_problem)
    profile_hash = "sha256:" + "a" * 64
    root_profile_hash = "sha256:" + "b" * 64
    selection_ref = "sha256:" + "c" * 64
    family_ref = ArtifactRef.model_construct(
        artifact_id="sha256:" + "d" * 64,
        kind="runtime.quality.generic_cycle_simulation_child_profile_family",
        media_type="application/json",
    )
    selected_profile = GenericCycleSimulationProfileV1.model_construct(
        profile_id="fixture-child-profile",
        profile_selection_ref=selection_ref,
        profile_selection_kind="n4_candidate_child",
        content_hash=profile_hash,
    )
    handoff = GenericCycleSimulationContextHandoffV1.model_construct(
        context=SimpleNamespace(design_problem_ref=revised_subject),
        profile=selected_profile,
        job_id="revision-job",
        run_id="revision-run",
        tenant_id="revision-tenant",
        cell_id="revision-cell",
        n4_child_profile_family_ref=family_ref,
    )
    child_selection = GenericCycleSimulationChildSelectionV1.model_construct(
        problem=revised_problem,
        full_child_problem_ref=revised_subject,
        profile_selection_ref=selection_ref,
        n4_child_profile_family_ref=family_ref,
    )

    with ControlledCandidateGateway() as gateway:
        registry, profile = _environment_and_registry(gateway.base_url)
        config = local_nl_gateway_config_for_profile(
            registry=registry,
            profile_id=profile.profile_id,
            gateway_environment=gateway.environment(),
            max_timeout_s=20,
        )
        issuer = LocalNLFixtureIssuer(
            profile_id=profile.profile_id,
            model_id=profile.model_id,
            endpoint=profile.base_url,
            config=config,
            questions=("controlled child revision",),
            issue=lambda *_args: None,
            simulation_profile_hashes=(root_profile_hash, profile_hash),
            simulation_candidate_intent="n4_unique_parent_source_members.v1",
        )
        client = LocalNLFixtureClient(
            job=LocalNLFixtureJob(
                issuer,
                LocalNLAuthenticatedJob(
                    tenant_id="revision-tenant",
                    cell_id="revision-cell",
                    job_id="revision-job",
                    run_id="revision-run",
                    actor_id="revision-actor",
                    role="policy_designer",
                ),
                "controlled child revision",
            ),
            config=config,
            profile={"profile_id": profile.profile_id, "model_id": profile.model_id},
            client_options={},
            compiler=False,
            n4_subject_ref=old_subject,
            simulation_profile_content_hash=profile_hash,
            simulation_candidate_intent="n4_unique_parent_source_members.v1",
        )

        rebound = rebind_local_n4_fixture_child_client(
            client,
            previous_problem_ref=old_subject,
            problem=revised_problem,
            handoff=handoff,
            child_selection=child_selection,
        )
        assert type(rebound) is LocalNLFixtureClient
        assert rebound is not client
        assert rebound.n4_subject_ref == revised_subject
        assert rebound.job is client.job
        assert rebound.simulation_profile_content_hash == profile_hash

        # A worker can lose its lease while the new client is being bound.
        # Do not install that client or dispatch with the stale grant.
        port = N4GenerationPort(
            model_id=profile.model_id,
            llm_client=client,
            revision_client_rebinder=rebind_local_n4_fixture_child_client,
        )
        lease = iter((True, False))
        with pytest.raises(
            GenerationCycleError, match="generation_cycle_n4_revision_lease_not_current"
        ):
            port.rebind_client_for_verified_child_revision(
                previous_problem=old_problem,
                problem=revised_problem,
                handoff=handoff,
                child_selection=child_selection,
                currentness_resolver=lambda: next(lease),
            )
        assert port._llm_client is client
        assert not gateway.compiler_request_bodies()
        port.rebind_client_for_verified_child_revision(
            previous_problem=old_problem,
            problem=revised_problem,
            handoff=handoff,
            child_selection=child_selection,
            currentness_resolver=lambda: True,
        )
        assert port._llm_client == rebound

        with pytest.raises(ValueError, match="revision_binding_mismatch"):
            rebind_local_n4_fixture_child_client(
                replace(client, n4_subject_ref="sha256:" + "e" * 64),
                previous_problem_ref=old_subject,
                problem=revised_problem,
                handoff=handoff,
                child_selection=child_selection,
            )
        with pytest.raises(ValueError, match="revision_binding_mismatch"):
            rebind_local_n4_fixture_child_client(
                client,
                previous_problem_ref=old_subject,
                problem=revised_problem,
                handoff=handoff.model_copy(update={"job_id": "foreign-job"}),
                child_selection=child_selection,
            )
        with pytest.raises(ValueError, match="revision_binding_mismatch"):
            rebind_local_n4_fixture_child_client(
                client,
                previous_problem_ref=old_subject,
                problem=revised_problem,
                handoff=handoff.model_copy(
                    update={
                        "profile": selected_profile.model_copy(
                            update={"content_hash": "sha256:" + "f" * 64}
                        )
                    }
                ),
                child_selection=child_selection,
            )
