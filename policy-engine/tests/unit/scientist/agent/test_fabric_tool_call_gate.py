"""Tests for exact route and observed tool-capability admission in Scientist fabric."""

from __future__ import annotations

from contextlib import nullcontext
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from polisyos.core.artifacts import ArtifactID, FileSystemCAS
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.llm import LLMProducerOperationBinding, TracedLLMClient
from polisyos.scholar.search.models import QueryGraph, ResearchBrief, WebEvidenceBundle
from polisyos.scientist.agent import fabric as fabric_module
from polisyos.scientist.agent.fabric import (
    ScientistAgentFabric,
    ScientistAgentFabricConfig,
    ScientistAgentFabricRequest,
)
from polisyos.scientist.agent.protocols import ProblemFrame
from polisyos.scientist.agent.tools.registry import ToolRegistry
from polisyos.scientist.agent.tools.tool_loop import ToolLoopResult
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
from polisyos.scientist.orchestration.llm.dispatch_budget import (
    GatewayRouteBudget,
    GatewayRouteTariff,
)
from polisyos.scientist.orchestration.llm.fallback_router import (
    EndpointConfig,
    FallbackRouter,
    LLMOperationRetryBudget,
)
from polisyos.scientist.orchestration.llm.profiles.models import ModelProfile
from polisyos.scientist.orchestration.llm.profiles.registry import ModelProfileRegistry
from polisyos.scientist.orchestration.llm.provider_verification import (
    ProviderCapabilityVerification,
    ProviderSyntheticProbeObservation,
    provider_endpoint_fingerprint,
    save_provider_verification,
)
from polisyos.scientist.orchestration.llm.simulated_gateway import SimulatedGatewayLLMClient

_MODEL = "qwen/local-model"
_PROFILE_ID = "qwen3_235b_gonka"
_ENDPOINT = "http://127.0.0.1:19191/v1"
_TOOL_SCHEMA_SHA256 = "a" * 64


def _profile() -> ModelProfile:
    return ModelProfile(
        profile_id=_PROFILE_ID,
        display_name="Test Qwen",
        description="Exact local profile for admission tests.",
        provider="gonka",
        model_id=_MODEL,
        base_url=_ENDPOINT,
        enabled=True,
    )


def _binding(profile: ModelProfile) -> LLMProducerOperationBinding:
    def selected_ref(kind: str) -> SelectedArtifactRef:
        digest = sha256(kind.encode()).hexdigest()
        return SelectedArtifactRef(
            artifact_id=ArtifactID.from_sha256_hex(digest),
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256=f"sha256:{digest}",
        )

    return LLMProducerOperationBinding(
        operation_ref=selected_ref("test.operation"),
        input_refs=(selected_ref("test.input"),),
        input_sha256=f"sha256:{sha256(b'input').hexdigest()}",
        result_schema_ref=selected_ref("test.schema"),
        consumer_ref=selected_ref("test.consumer"),
        permission_ref=selected_ref("test.permission"),
        profile_id=profile.profile_id,
        profile_fingerprint=profile.verification_fingerprint,
        endpoint_fingerprint=provider_endpoint_fingerprint(profile.base_url),
        operation_id="test-operation",
        spend_identity="fabric-tool-test",
    )


def _route_budget(
    tmp_path: Path,
    profile: ModelProfile,
    binding: LLMProducerOperationBinding,
    *,
    route: str | None = None,
) -> GatewayRouteBudget:
    ledger = FileBudgetLedger(tmp_path / "budget.json")
    ledger.load_or_bootstrap(
        BudgetState(
            limits={
                binding.spend_identity: BudgetLimit(
                    key=binding.spend_identity,
                    max_usd=Decimal("1.00"),
                )
            }
        )
    )
    cas = FileSystemCAS(tmp_path / "cas")
    tariff = GatewayRouteTariff(
        tariff_id="test:exact-route",
        provider_route=route or profile.base_url,
        model=profile.model_id,
        provider_receipt_public_key="b" * 64,
        max_charge_usd=Decimal("0.25"),
        max_request_bytes=20_000,
        max_completion_tokens=128,
        max_timeout_s=30,
        tools_allowed=True,
        response_format_allowed=True,
    )
    return GatewayRouteBudget(
        ledger=ledger,
        cas=cas,
        tariff=tariff,
        budget_key=binding.spend_identity,
        attempt_number=1,
        operation_binding=binding,
    )


def _routed_client(profile: ModelProfile, binding: LLMProducerOperationBinding) -> TracedLLMClient:
    router = FallbackRouter(
        [
            EndpointConfig(
                url=profile.base_url,
                model=profile.model_id,
                provider_hint=profile.provider,
            )
        ],
        dispatch_admission=lambda _dispatch: nullcontext(),
        operation_binding=binding,
    )
    return TracedLLMClient(
        router,
        model_name=profile.model_id,
        provider_name=profile.provider,
    )


def test_model_name_and_legacy_environment_flags_do_not_authorize_live_tools(
    monkeypatch,
) -> None:
    monkeypatch.delenv("POLISYOS_LLM_SIMULATION_MODE", raising=False)
    monkeypatch.setenv("POLISYOS_QWEN_GONKA_TOOL_CALLING_VERIFIED", "true")
    monkeypatch.setenv("POLISYOS_QWEN_GONKA_TOOL_CALLING_EMERGENCY_OVERRIDE", "true")

    assert not fabric_module._tool_calling_allowed(_MODEL)
    assert (
        fabric_module._tool_calling_denial_reason(
            client=object(),
            model_name=_MODEL,
            route_budget=None,
            operation_binding=None,
            tools_sha256=_TOOL_SCHEMA_SHA256,
        )
        == "live_tool_calling_requires_traced_gateway_client"
    )


def test_scholar_loop_gets_one_finite_budget_for_all_model_turns() -> None:
    profile = _profile()
    binding = _binding(profile)
    client = _routed_client(profile, binding)

    budget = fabric_module._tool_loop_operation_retry_budget(client, max_iterations=3)

    assert budget.max_physical_attempts == 3
    assert 0 < budget.remaining_s <= 180


@pytest.mark.asyncio
async def test_fabric_passes_budget_and_managed_completion_gate_to_scholar_loop(
    monkeypatch,
    tmp_path: Path,
) -> None:
    profile = _profile()
    binding = _binding(profile)
    client = _routed_client(profile, binding)
    brief = ResearchBrief(question="Research policy effects")
    bundle = WebEvidenceBundle(
        bundle_id="test-web-evidence",
        brief=brief,
        query_graph=QueryGraph(brief=brief),
    )

    class _SearchService:
        async def deep_search(self, **_kwargs):
            return bundle

    captured: dict[str, object] = {}

    async def _capture_tool_loop(**kwargs):
        captured.update(kwargs)
        return ToolLoopResult(content="done")

    monkeypatch.setattr(fabric_module, "_tool_calling_denial_reason", lambda **_kwargs: None)
    monkeypatch.setattr(
        fabric_module,
        "build_scholar_search_tool_registry",
        lambda _service: ToolRegistry(),
    )
    monkeypatch.setattr(
        fabric_module,
        "_selected_scholar_tool_schema_sha256",
        lambda *_args, **_kwargs: _TOOL_SCHEMA_SHA256,
    )
    monkeypatch.setattr(fabric_module, "run_tool_loop", _capture_tool_loop)

    problem_frame = ProblemFrame(
        frame_id="test-frame",
        domain="economic",
        problem_statement="Research policy effects",
    )
    search_service = _SearchService()
    request = ScientistAgentFabricRequest(
        run_id="test-run",
        variant_id="test-variant",
        model_name=profile.model_id,
        llm_client=client,
        problem_frame=problem_frame,
        data_context={},
        drafter=None,
        formalizer=None,
        critic=None,
        artifact_store=FileSystemCAS(tmp_path / "cas"),
        max_iterations=3,
        search_service=search_service,
        tool_calling_operation_binding=binding,
    )
    state = SimpleNamespace(
        problem_frame=problem_frame,
        data_context={},
        traces={},
        metrics={},
        web_bundle=None,
        tool_loop_result=None,
    )
    fabric = ScientistAgentFabric(
        config=ScientistAgentFabricConfig(web_search_enabled=True, max_tool_loop_iterations=3)
    )

    await fabric._apply_grounding(
        request=request,
        state=state,
        search_service=search_service,
    )

    retry_budget = captured["operation_retry_budget"]
    assert isinstance(retry_budget, LLMOperationRetryBudget)
    assert retry_budget.max_physical_attempts == 3
    assert captured["require_complete_tool_call_response"] is True


def test_explicit_simulation_requires_the_actual_simulator_client(monkeypatch) -> None:
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "true")
    simulated = SimulatedGatewayLLMClient(model=_MODEL)
    traced_simulator = TracedLLMClient(
        simulated,
        model_name=_MODEL,
        provider_name="simulated_gateway",
    )

    assert (
        fabric_module._tool_calling_denial_reason(
            client=traced_simulator,
            model_name=_MODEL,
            route_budget=None,
            operation_binding=None,
            tools_sha256=_TOOL_SCHEMA_SHA256,
        )
        is None
    )
    assert (
        fabric_module._tool_calling_denial_reason(
            client=object(),
            model_name=_MODEL,
            route_budget=None,
            operation_binding=None,
            tools_sha256=_TOOL_SCHEMA_SHA256,
        )
        == "simulation_mode_requires_exact_simulated_client"
    )


def test_fake_tool_verification_without_ledger_observation_stays_closed(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("POLISYOS_LLM_SIMULATION_MODE", raising=False)
    monkeypatch.setenv("POLISYOS_PROVIDER_VERIFICATION_DIR", str(tmp_path / "verifications"))
    profile = _profile()
    binding = _binding(profile)
    registry = ModelProfileRegistry.get_instance()
    monkeypatch.setattr(
        registry, "get", lambda profile_id: profile if profile_id == _PROFILE_ID else None
    )
    budget = _route_budget(tmp_path, profile, binding)
    client = _routed_client(profile, binding)

    # This JSON claims tool support and carries plausible attempt IDs, but no
    # selected CAS/ledger observation exists for the IDs.
    verification = ProviderCapabilityVerification(
        profile_id=profile.profile_id,
        provider=profile.provider,
        model_id=profile.model_id,
        base_url=profile.base_url,
        model_available_verified=True,
        diagnostic_only=False,
        verified_capabilities=["tool_calling"],
        successful_probe_observations=[
            ProviderSyntheticProbeObservation(
                capability="tool_calling",
                input_bytes=512,
                context_tokens=32,
                probe_payload_sha256=sha256(b"unreconciled synthetic payload").hexdigest(),
                physical_attempt_id="c" * 32,
                producer_event_id="gateway:" + "c" * 32,
                tools_sha256=_TOOL_SCHEMA_SHA256,
            )
        ],
    )
    save_provider_verification(verification)

    assert (
        fabric_module._tool_calling_denial_reason(
            client=client,
            model_name=profile.model_id,
            route_budget=budget,
            operation_binding=binding,
            tools_sha256=_TOOL_SCHEMA_SHA256,
        )
        == "tool_calling_observation_not_reconciled"
    )

    shifted_budget = _route_budget(
        tmp_path / "shifted",
        profile,
        binding,
        route="http://127.0.0.1:19192/v1",
    )
    assert (
        fabric_module._tool_calling_denial_reason(
            client=client,
            model_name=profile.model_id,
            route_budget=shifted_budget,
            operation_binding=binding,
            tools_sha256=_TOOL_SCHEMA_SHA256,
        )
        == "selected_route_profile_mismatch"
    )
