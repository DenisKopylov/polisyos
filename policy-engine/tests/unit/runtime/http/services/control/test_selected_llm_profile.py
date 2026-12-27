"""Profile selection stays bound to one exact provider endpoint."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from polisyos.core.contracts.control import NaturalLanguageRunRequest
from polisyos.runtime.http.services.control.selected_llm_profile import (
    AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY,
    RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY,
    gateway_config_for_selected_profile,
    require_single_nl_profile_selection,
    require_supported_control_nl_job_profile_family,
    resolve_nl_profile_selection,
    retain_user_llm_profile_choice,
    selected_llm_profile_from_model,
    verify_selected_profile_payload,
)
from polisyos.scientist.orchestration.llm.factory import GatewayLLMConfig
from polisyos.scientist.orchestration.llm.profiles.models import ModelProfile
from polisyos.scientist.orchestration.llm.profiles.registry import ModelProfileRegistry


def _profile(
    profile_id: str,
    base_url: str,
    *,
    enabled: bool = True,
    description: str = "",
    model_id: str = "shared-model",
) -> ModelProfile:
    return ModelProfile(
        profile_id=profile_id,
        display_name=profile_id,
        description=description,
        provider="openai",
        model_id=model_id,
        base_url=base_url,
        enabled=enabled,
    )


def _registry() -> ModelProfileRegistry:
    registry = ModelProfileRegistry()
    registry.register(_profile("primary", "https://gateway-a.example/v1"))
    registry.register(_profile("secondary", "https://gateway-b.example/v1"))
    return registry


def test_public_nl_profile_selection_refuses_unorchestrated_profile_families() -> None:
    require_single_nl_profile_selection(0)
    require_single_nl_profile_selection(1)
    with pytest.raises(ValueError, match="llm_multi_profile_comparison_not_orchestrated"):
        require_single_nl_profile_selection(2)


def test_persisted_nl_profile_family_is_refused_before_worker_setup() -> None:
    require_supported_control_nl_job_profile_family(
        {
            "selected_llm_profile": {"profile_id": "one"},
            "nl_request_snapshot": {"request": {"llm_profile_ids": ["one"]}},
        }
    )
    with pytest.raises(ValueError, match="llm_multi_profile_comparison_not_orchestrated"):
        require_supported_control_nl_job_profile_family(
            {
                "selected_llm_profiles": [
                    {"profile_id": "one"},
                    {"profile_id": "two"},
                ],
                "nl_request_snapshot": {"request": {"llm_profile_ids": ["one", "two"]}},
            }
        )


def test_explicit_profile_selects_only_its_model_and_endpoint() -> None:
    registry = _registry()
    request = NaturalLanguageRunRequest(
        request="Compare two policy designs.",
        llm_profile_ids=["primary"],
        llm_model="shared-model",
        llm_models=["shared-model"],
    )

    selected, models = resolve_nl_profile_selection(request, registry)

    assert selected is not None
    assert selected.profile_id == "primary"
    assert selected.base_url == "https://gateway-a.example/v1"
    assert models == ["shared-model"]
    assert selected.endpoint_fingerprint.startswith("sha256:")
    assert selected.selection_fingerprint.startswith("sha256:")


def test_multi_profile_selection_refuses_duplicate_model_bindings() -> None:
    with pytest.raises(ValueError, match="natural_language_llm_profile_selection_shape_mismatch"):
        NaturalLanguageRunRequest(
            request="Do not collapse two recipients into one model variant.",
            llm_profile_ids=["primary", "secondary"],
            llm_models=["shared-model", "shared-model"],
        )


def test_same_model_requires_an_explicit_profile_id() -> None:
    with pytest.raises(ValueError, match="llm_profile_selection_required"):
        resolve_nl_profile_selection(
            NaturalLanguageRunRequest(
                request="Compare two policy designs.",
                llm_model="shared-model",
            ),
            _registry(),
        )


@pytest.mark.parametrize(
    ("request_payload", "reason"),
    [
        (
            NaturalLanguageRunRequest(
                request="Compare two policy designs.",
                llm_profile_ids=["primary"],
                llm_model="different-model",
            ),
            "llm_profile_model_mismatch",
        ),
        (
            NaturalLanguageRunRequest.model_construct(
                request="Compare two policy designs.",
                llm_profile_ids=["missing"],
            ),
            "llm_profile_unavailable",
        ),
    ],
)
def test_profile_selection_rejects_unresolved_or_conflicting_identity(
    request_payload: NaturalLanguageRunRequest,
    reason: str,
) -> None:
    with pytest.raises(ValueError, match=reason):
        resolve_nl_profile_selection(request_payload, _registry())


def test_profile_selection_contract_rejects_multiple_models() -> None:
    with pytest.raises(ValueError, match="natural_language_llm_profile_selection_shape_mismatch"):
        NaturalLanguageRunRequest(
            request="Compare two policy designs.",
            llm_profile_ids=["primary"],
            llm_models=["shared-model", "different-model"],
        )


def test_queued_selection_reopens_full_registry_profile_content() -> None:
    registry = _registry()
    profile = registry.get("primary")
    assert profile is not None
    selected = selected_llm_profile_from_model(profile)

    reopened, matched = verify_selected_profile_payload(
        selected.as_payload(), registry, model_id="shared-model"
    )

    assert reopened == selected
    assert matched == profile
    registry.register(
        profile.model_copy(update={"description": "Changed after queueing"}),
        override=True,
    )
    with pytest.raises(ValueError, match="llm_profile_selection_stale"):
        verify_selected_profile_payload(selected.as_payload(), registry, model_id="shared-model")


def test_gateway_config_cannot_send_credentials_to_another_endpoint() -> None:
    profile = _profile("primary", "https://gateway-a.example/v1")
    selected = selected_llm_profile_from_model(profile)
    config = GatewayLLMConfig(
        base_url="https://gateway-b.example/v1",
        api_key="sk-test-key-123456789",
        max_retries=4,
        fallback_urls=("https://gateway-c.example/v1",),
        cache_maxsize=10,
        cache_ttl_s=30,
    )

    with pytest.raises(ValueError, match="llm_profile_gateway_recipient_mismatch"):
        gateway_config_for_selected_profile(selected, profile, config)

    pinned = gateway_config_for_selected_profile(
        selected,
        profile,
        replace(config, base_url=profile.base_url),
    )
    assert pinned.base_url == selected.base_url
    assert pinned.default_provider == profile.provider
    assert pinned.fallback_urls == ()
    assert pinned.max_retries == 0
    assert pinned.cache_maxsize == 0
    assert pinned.cache_ttl_s == 0


def test_gateway_config_rejects_a_profile_that_does_not_match_the_selection() -> None:
    selected_profile = _profile("primary", "https://gateway-a.example/v1")
    selected = selected_llm_profile_from_model(selected_profile)
    other_profile = selected_profile.model_copy(
        update={"profile_id": "other", "preset_id": "other-preset"}
    )
    config = GatewayLLMConfig(
        base_url=selected_profile.base_url,
        api_key="sk-test-key-123456789",
    )

    with pytest.raises(ValueError, match="llm_profile_gateway_profile_mismatch"):
        gateway_config_for_selected_profile(selected, other_profile, config)


def test_selected_profile_rejects_disabled_profile() -> None:
    with pytest.raises(ValueError, match="llm_profile_unavailable"):
        resolve_nl_profile_selection(
            NaturalLanguageRunRequest(
                request="Compare two policy designs.",
                llm_profile_ids=["primary"],
            ),
            _registry_with_disabled_primary(),
        )


def test_selected_live_route_requires_an_operation_and_spend_owner() -> None:
    from polisyos.runtime.http.services.control.nl_pipeline import (
        NaturalLanguagePipelineRefusalError,
        _selected_dispatch_kwargs,
    )

    with pytest.raises(NaturalLanguagePipelineRefusalError) as exc_info:
        _selected_dispatch_kwargs(
            context={"_policyos_selected_llm_profile": {"profile_id": "primary"}},
            config=GatewayLLMConfig(
                base_url="https://gateway-a.example/v1",
                api_key="sk-test-key-123456789",
            ),
        )

    assert exc_info.value.code == "llm_profile_dispatch_admission_not_established"


def test_selected_nl_dispatch_uses_worker_registry_and_keeps_it_out_of_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.http.services.control.nl_pipeline import (
        _selected_gateway_config,
        _selected_profile_prompt_context,
    )
    from polisyos.runtime.http.services.control.selected_llm_profile import (
        SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY,
    )

    registry = _registry()
    profile = registry.get("primary")
    assert profile is not None
    selected = selected_llm_profile_from_model(profile)
    retained_choice = retain_user_llm_profile_choice(
        selected,
        {
            "schema_version": "polisyos.runtime.control_nl_request_snapshot.v7",
            "request": {"llm_profile_ids": [selected.profile_id]},
            "normalized_llm_models": [selected.model_id],
        },
    )
    config = GatewayLLMConfig(
        base_url=profile.base_url,
        api_key="sk-test-profile-key-123456789",
        default_provider=profile.provider,
    )

    def _unexpected_singleton(cls: type[ModelProfileRegistry]) -> ModelProfileRegistry:
        del cls
        raise AssertionError("selected NL dispatch must keep the worker-injected registry")

    def _from_env(cls: type[GatewayLLMConfig]) -> GatewayLLMConfig:
        del cls
        return config

    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
    monkeypatch.setattr(ModelProfileRegistry, "get_instance", classmethod(_unexpected_singleton))
    monkeypatch.setattr(GatewayLLMConfig, "from_env", classmethod(_from_env))

    selected_config = _selected_gateway_config(
        context={
            "_policyos_selected_llm_profile": selected.as_payload(),
            AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY: retained_choice.request_snapshot_payload,
            RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY: retained_choice,
            SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY: registry,
        },
        model_name=selected.model_id,
    )

    assert selected_config is not None
    assert selected_config.profile_registry is registry
    assert selected_config.base_url == "https://gateway-a.example/v1"
    prompt_context = _selected_profile_prompt_context(
        {
            "candidate_context": {"jurisdiction": "Example"},
            "_policyos_selected_llm_profile": selected.as_payload(),
            AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY: retained_choice.request_snapshot_payload,
            RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY: retained_choice,
            "_policyos_selected_llm_dispatch": {
                "dispatch_admission": lambda _dispatch: None,
            },
            SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY: registry,
        }
    )
    assert prompt_context["candidate_context"] == {"jurisdiction": "Example"}
    assert "_policyos_selected_llm_profile" not in prompt_context
    assert AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY not in prompt_context
    assert RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY not in prompt_context
    assert "_policyos_selected_llm_dispatch" not in prompt_context
    assert SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY not in prompt_context


def test_user_choice_binding_rejects_mixed_same_model_profile_snapshot() -> None:
    profile = _profile("primary", "https://gateway-a.example/v1")
    selected = selected_llm_profile_from_model(profile)

    with pytest.raises(ValueError, match="llm_profile_selection_request_snapshot_mismatch"):
        retain_user_llm_profile_choice(
            selected,
            {
                "request": {"llm_profile_ids": ["secondary"]},
                "normalized_llm_models": [selected.model_id],
            },
        )


def test_nl_gateway_client_consumes_retained_choice_before_simulated_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.http.services.control.nl_pipeline import _nl_gateway_client
    from polisyos.runtime.http.services.control.selected_llm_profile import (
        SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY,
    )

    registry = _registry()
    primary = registry.get("primary")
    assert primary is not None
    selected = selected_llm_profile_from_model(primary)
    retained_choice = retain_user_llm_profile_choice(
        selected,
        {
            "request": {"llm_profile_ids": ["primary"]},
            "normalized_llm_models": [selected.model_id],
        },
    )
    captured: dict[str, object] = {}
    result = object()

    def _client(**kwargs: object) -> object:
        captured.update(kwargs)
        return result

    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setattr(
        "polisyos.runtime.http.services.control.nl_pipeline.create_traced_gateway_client",
        _client,
    )

    client = _nl_gateway_client(
        context={
            "_policyos_selected_llm_profile": selected.as_payload(),
            AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY: retained_choice.request_snapshot_payload,
            RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY: retained_choice,
            SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY: registry,
        },
        model_name=selected.model_id,
        compiler=False,
    )

    assert client is result
    assert captured["model_name"] == "shared-model"
    assert captured["config"] is None
    assert captured["allow_simulation"] is True

    other = _profile("tertiary", "https://gateway-c.example/v1", model_id="other-model")
    registry.register(other)
    selected_other = selected_llm_profile_from_model(other)
    multi_snapshot = {
        "request": {"llm_profile_ids": ["primary", "tertiary"]},
        "normalized_llm_models": ["shared-model", "other-model"],
    }
    retained_other = retain_user_llm_profile_choice(selected_other, multi_snapshot)
    client = _nl_gateway_client(
        context={
            "_policyos_selected_llm_profile": selected_other.as_payload(),
            AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY: retained_other.request_snapshot_payload,
            RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY: retained_other,
            SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY: registry,
        },
        model_name="other-model",
        compiler=False,
    )
    assert client is result
    assert captured["model_name"] == "other-model"


def test_nl_gateway_client_refuses_forged_mixed_profile_before_client_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.http.services.control.nl_pipeline import (
        NaturalLanguagePipelineRefusalError,
        _nl_gateway_client,
    )

    registry = _registry()
    primary = registry.get("primary")
    secondary = registry.get("secondary")
    assert primary is not None and secondary is not None
    selected = selected_llm_profile_from_model(primary)
    retained_choice = retain_user_llm_profile_choice(
        selected,
        {
            "request": {"llm_profile_ids": ["primary"]},
            "normalized_llm_models": [selected.model_id],
        },
    )
    called = False

    def _unexpected_client(**_kwargs: object) -> object:
        nonlocal called
        called = True
        raise AssertionError("a forged profile choice reached gateway creation")

    monkeypatch.setattr(
        "polisyos.runtime.http.services.control.nl_pipeline.create_traced_gateway_client",
        _unexpected_client,
    )

    with pytest.raises(NaturalLanguagePipelineRefusalError) as exc_info:
        _nl_gateway_client(
            context={
                "_policyos_selected_llm_profile": selected_llm_profile_from_model(
                    secondary
                ).as_payload(),
                AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY: retained_choice.request_snapshot_payload,
                RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY: retained_choice,
            },
            model_name=selected.model_id,
            compiler=False,
        )

    assert exc_info.value.code == "llm_profile_dispatch_admission_not_established"
    assert called is False


def test_nl_gateway_client_refuses_other_request_with_same_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.http.services.control.nl_pipeline import (
        NaturalLanguagePipelineRefusalError,
        _nl_gateway_client,
    )
    from polisyos.runtime.http.services.control.selected_llm_profile import (
        SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY,
    )

    registry = _registry()
    primary = registry.get("primary")
    assert primary is not None
    selected = selected_llm_profile_from_model(primary)
    current_choice = retain_user_llm_profile_choice(
        selected,
        {
            "request": {
                "request": "current authorized request",
                "llm_profile_ids": ["primary"],
            },
            "normalized_llm_models": [selected.model_id],
        },
    )
    other_choice = retain_user_llm_profile_choice(
        selected,
        {
            "request": {
                "request": "different authorized request",
                "llm_profile_ids": ["primary"],
            },
            "normalized_llm_models": [selected.model_id],
        },
    )
    called = False

    def _unexpected_client(**_kwargs: object) -> object:
        nonlocal called
        called = True
        raise AssertionError("a different request binding reached gateway creation")

    monkeypatch.setattr(
        "polisyos.runtime.http.services.control.nl_pipeline.create_traced_gateway_client",
        _unexpected_client,
    )

    with pytest.raises(NaturalLanguagePipelineRefusalError) as exc_info:
        _nl_gateway_client(
            context={
                "_policyos_selected_llm_profile": selected.as_payload(),
                AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY: current_choice.request_snapshot_payload,
                RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY: other_choice,
                SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY: registry,
            },
            model_name=selected.model_id,
            compiler=False,
        )

    assert exc_info.value.code == "llm_profile_dispatch_admission_not_established"
    assert called is False


def test_retained_choice_binds_private_context_without_replaying_it_to_the_compiler() -> None:
    selected = selected_llm_profile_from_model(_profile("primary", "https://gateway-a.example/v1"))

    def snapshot(receipt: str) -> dict[str, object]:
        return {
            "request": {
                "request": "same user question",
                "llm_profile_ids": [selected.profile_id],
                "context": {
                    "policy_capacity_candidate": {"handoff_ref": {"artifact_id": receipt}},
                    "other_worker_only_data": "private marker",
                },
            },
            "normalized_llm_models": [selected.model_id],
        }

    previous = snapshot("old-receipt")
    original = retain_user_llm_profile_choice(selected, previous)
    successor = retain_user_llm_profile_choice(selected, snapshot("new-receipt"))
    expected = json.dumps(previous, sort_keys=True, separators=(",", ":")).encode()
    assert json.loads(original.request_snapshot_payload) == {
        "schema_version": "polisyos.runtime.nl_dispatch_binding.v1",
        "request_sha256": hashlib.sha256(expected).hexdigest(),
        "selection_fingerprint": selected.selection_fingerprint,
    }
    for marker in (
        "old-receipt",
        "private marker",
        "same user question",
        "policy_capacity_candidate",
    ):
        assert marker not in original.request_snapshot_payload
        assert marker not in repr(original)
    assert original.matches(
        selected.as_payload(),
        model_id=selected.model_id,
        request_snapshot_payload=retain_user_llm_profile_choice(
            selected, previous
        ).request_snapshot_payload,
    )
    assert not original.matches(
        selected.as_payload(),
        model_id=selected.model_id,
        request_snapshot_payload=successor.request_snapshot_payload,
    )


def test_retained_choice_recomputes_snapshot_digest_after_mutation() -> None:
    profile = _profile("primary", "https://gateway-a.example/v1")
    selected = selected_llm_profile_from_model(profile)
    retained = retain_user_llm_profile_choice(
        selected,
        {
            "request": {"request": "current request", "llm_profile_ids": ["primary"]},
            "normalized_llm_models": [selected.model_id],
        },
    )
    forged = replace(retained, request_snapshot_fingerprint="sha256:" + "0" * 64)

    assert not forged.matches(
        selected.as_payload(),
        model_id=selected.model_id,
        request_snapshot_payload=retained.request_snapshot_payload,
    )


def test_nl_gateway_client_requires_retained_explicit_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.http.services.control.nl_pipeline import (
        NaturalLanguagePipelineRefusalError,
        _nl_gateway_client,
    )
    from polisyos.runtime.http.services.control.selected_llm_profile import (
        SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY,
    )

    registry = _registry()
    primary = registry.get("primary")
    assert primary is not None
    selected = selected_llm_profile_from_model(primary)
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
    called = False

    def _unexpected_client(**_kwargs: object) -> object:
        nonlocal called
        called = True
        raise AssertionError("an unretained profile choice reached gateway creation")

    monkeypatch.setattr(
        "polisyos.runtime.http.services.control.nl_pipeline.create_traced_gateway_client",
        _unexpected_client,
    )

    with pytest.raises(NaturalLanguagePipelineRefusalError) as exc_info:
        _nl_gateway_client(
            context={
                "_policyos_selected_llm_profile": selected.as_payload(),
                SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY: registry,
            },
            model_name=selected.model_id,
            compiler=False,
        )

    assert exc_info.value.code == "llm_profile_dispatch_admission_not_established"
    assert called is False


def test_nl_gateway_client_refuses_stale_profile_after_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.http.services.control.nl_pipeline import _nl_gateway_client
    from polisyos.runtime.http.services.control.selected_llm_profile import (
        SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY,
    )

    registry = _registry()
    primary = registry.get("primary")
    assert primary is not None
    selected = selected_llm_profile_from_model(primary)
    retained_choice = retain_user_llm_profile_choice(
        selected,
        {
            "request": {"llm_profile_ids": ["primary"]},
            "normalized_llm_models": [selected.model_id],
        },
    )
    registry.register(
        primary.model_copy(update={"description": "Changed after admission"}),
        override=True,
    )
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
    called = False

    def _unexpected_client(**_kwargs: object) -> object:
        nonlocal called
        called = True
        raise AssertionError("a stale profile choice reached gateway creation")

    monkeypatch.setattr(
        "polisyos.runtime.http.services.control.nl_pipeline.create_traced_gateway_client",
        _unexpected_client,
    )

    with pytest.raises(ValueError, match="llm_profile_selection_stale"):
        _nl_gateway_client(
            context={
                "_policyos_selected_llm_profile": selected.as_payload(),
                AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY: retained_choice.request_snapshot_payload,
                RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY: retained_choice,
                SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY: registry,
            },
            model_name=selected.model_id,
            compiler=False,
        )

    assert called is False


def test_profileless_snapshot_versions_keep_their_original_request_shape() -> None:
    from polisyos.core.contracts.runtime import TemporalScope
    from polisyos.runtime.http.services.control.job_attempt_publication import (
        _nl_request_snapshot_request_values,
        _nl_request_snapshot_schema,
    )

    requests = (
        (
            NaturalLanguageRunRequest(request="v1 request", llm_model="shared-model"),
            ".v1",
        ),
        (
            NaturalLanguageRunRequest(
                request="v2 request",
                joint_interaction_candidate_intent="n4_unique_parent_source_members.v1",
            ),
            ".v2",
        ),
        (
            NaturalLanguageRunRequest(
                request="v3 request",
                temporal_scope=TemporalScope(branch="main"),
            ),
            ".v3",
        ),
        (
            NaturalLanguageRunRequest(
                request="v4 request",
                run_budget_usd=1.0,
                run_budget_scope="hard_total_usd",
            ),
            ".v4",
        ),
        (
            NaturalLanguageRunRequest(
                request="v5 request",
                run_budget_usd=1.0,
                run_budget_scope="metered_paid_producers_and_bounded_candidate",
                candidate_acquisition_intent="bounded_experiment_voi_unknown",
            ),
            ".v5",
        ),
        (
            NaturalLanguageRunRequest(
                request="v6 request",
                memory_use_intent="advisory_run_memory.v1",
            ),
            ".v6",
        ),
    )

    for request, expected_version in requests:
        assert _nl_request_snapshot_schema(request).endswith(expected_version)
        assert "llm_profile_ids" not in _nl_request_snapshot_request_values(request)

    selected_request = NaturalLanguageRunRequest(
        request="selected profile request",
        llm_profile_ids=["primary"],
        llm_model="shared-model",
    )
    assert _nl_request_snapshot_schema(selected_request).endswith(".v7")
    assert _nl_request_snapshot_request_values(selected_request)["llm_profile_ids"] == ["primary"]


@pytest.mark.asyncio
async def test_served_profile_launch_uses_custom_registry_and_refuses_live_route(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from polisyos.core.contracts.runtime import TemporalScope
    from polisyos.core.security.identity import PolicyOSRole, UserIdentityClaims
    from polisyos.runtime.http.errors import RuntimeHTTPError
    from polisyos.runtime.http.execution_policy import RuntimePrincipal
    from polisyos.runtime.http.services.control.job_nl_context import _ControlNLJobContext
    from polisyos.runtime.http.services.control.selected_llm_profile import (
        SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY,
    )
    from tests._helpers.control_worker import dispatch_one_control_job
    from tests._helpers.runtime_http import _build_control_service
    from tests.unit.runtime.http.control_service_test_support import (
        bound_nl_authorization_proof,
    )

    service = _build_control_service(tmp_path)
    registry = _registry()
    service._registry_providers = replace(
        service._registry_providers,
        model_profiles=registry,
    )
    claims = UserIdentityClaims(
        sub="profile-user",
        email="profile-user@example.test",
        tenant_id="profile-tenant",
        cell_id="profile-cell",
        roles=frozenset({PolicyOSRole.ANALYST}),
        mfa_verified=True,
        iss="https://idp.example/realms/polisyos",
        aud="polisyos-web",
        exp=9_999_999_999,
        iat=1,
        jti="profile-test-jwt",
    )
    principal = RuntimePrincipal.from_user_claims(claims)

    def _unexpected_singleton(cls: type[ModelProfileRegistry]) -> ModelProfileRegistry:
        del cls
        raise AssertionError("served profile launch must use injected providers")

    monkeypatch.setattr(ModelProfileRegistry, "get_instance", classmethod(_unexpected_singleton))
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    simulation_request = NaturalLanguageRunRequest(
        request="Evaluate this candidate policy design.",
        llm_profile_ids=["primary"],
        llm_model="shared-model",
        context={RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY: {"profile_id": "secondary"}},
        temporal_scope=TemporalScope(branch="main"),
    )
    try:
        launch = await service.launch_nl_run(
            simulation_request,
            principal=principal,
            authorization_proof=bound_nl_authorization_proof(claims, simulation_request),
        )
        job = service._control_store.get_job(launch.job_id)
        assert job is not None
        payload = service._load_payload_ref(
            str(job.payload_ref),
            kind="runtime.control_job_payload.natural_language_run",
        )
        assert payload["selected_llm_profile"]["profile_id"] == "primary"
        created = service._control_store.get_job_created_event_payload(job.job_id)
        assert (
            created["nl_queue_profile_fingerprint"]
            == (payload["selected_llm_profile"]["profile_fingerprint"])
        )
        assert job.progress["llm_profile_queue"]["status"] == "queued"
        snapshot = payload["nl_request_snapshot"]
        assert set(snapshot) == {
            "schema_version",
            "digest_profile",
            "request",
            "normalized_llm_models",
        }
        assert snapshot["request"]["llm_profile_ids"] == ["primary"]
        assert snapshot["schema_version"] == "polisyos.runtime.control_nl_request_snapshot.v7"
        assert snapshot["request"]["temporal_scope"] == {"branch": "main"}
        assert snapshot["normalized_llm_models"] == ["shared-model"]
        from polisyos.runtime.http.services.control.job_attempt_publication import (
            _NL_AUTHORIZATION_RECEIPT_KEY,
            _validate_nl_request_snapshot,
        )

        authorization_receipt = payload[_NL_AUTHORIZATION_RECEIPT_KEY]
        snapshot_without_profile = {
            **snapshot,
            "request": {
                key: value for key, value in snapshot["request"].items() if key != "llm_profile_ids"
            },
        }
        with pytest.raises(
            ValueError,
            match="nl_authorized_request_profile_selection_snapshot_mismatch",
        ):
            _validate_nl_request_snapshot(
                {**payload, "nl_request_snapshot": snapshot_without_profile},
                authorization_receipt,
            )
        with pytest.raises(
            ValueError,
            match="nl_authorized_request_profile_selection_downgrade",
        ):
            _validate_nl_request_snapshot(
                {
                    **payload,
                    "nl_request_snapshot": {
                        **snapshot,
                        "schema_version": "polisyos.runtime.control_nl_request_snapshot.v6",
                    },
                },
                authorization_receipt,
            )
        with pytest.raises(
            ValueError,
            match="nl_authorized_request_profile_selection_snapshot_mismatch",
        ):
            _validate_nl_request_snapshot(
                {key: value for key, value in payload.items() if key != "selected_llm_profile"},
                authorization_receipt,
            )

        observed: dict[str, object] = {}
        stop = "selected_profile_context_observed_before_planner"

        def stop_before_planner(context: _ControlNLJobContext) -> None:
            compiler_context = context.compiler_context
            assert isinstance(compiler_context, dict)
            observed["profile_registry"] = compiler_context.get(
                SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY
            )
            observed["retained_choice"] = compiler_context.get(
                RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY
            )
            observed[AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY] = compiler_context.get(
                AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY
            )
            raise RuntimeError(stop)

        monkeypatch.setattr(service, "_execute_control_nl_job", stop_before_planner)
        assert (
            dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=launch.job_id,
            )
            == launch.job_id
        )
        status = service.get_job_status(launch.job_id)
        assert status.state == "failed" and status.error_message == stop
        assert observed["profile_registry"] is registry
        retained_choice = observed["retained_choice"]
        assert retained_choice is not None
        assert retained_choice.selected.profile_id == "primary"
        assert retained_choice.request_profile_id == "primary"
        assert retained_choice.request_model_id == "shared-model"
        assert retained_choice.request_snapshot_fingerprint.startswith("sha256:")
        assert observed[AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY] == (
            retained_choice.request_snapshot_payload
        )

        multi_request = NaturalLanguageRunRequest(
            request="Compare two explicitly selected local profile variants.",
            llm_profile_ids=["primary", "secondary"],
            llm_models=["shared-model", "other-model"],
        )
        with pytest.raises(RuntimeHTTPError) as multi_error:
            await service.launch_nl_run(
                multi_request,
                principal=principal,
                authorization_proof=object(),
            )
        assert multi_error.value.code == "llm_multi_profile_comparison_not_orchestrated"

        monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
        monkeypatch.setenv("POLISYOS_LLM_GATEWAY_BASE_URL", "https://gateway-a.example/v1")
        monkeypatch.setenv("POLISYOS_LLM_GATEWAY_API_KEY", "sk-test-profile-key-123456789")
        monkeypatch.setenv("POLISYOS_LLM_GATEWAY_PROVIDER", "openai")
        live_request = NaturalLanguageRunRequest(
            request="Run the live candidate policy design.",
            llm_profile_ids=["primary"],
            llm_model="shared-model",
        )
        with pytest.raises(RuntimeHTTPError) as exc_info:
            await service.launch_nl_run(
                live_request,
                principal=principal,
                authorization_proof=bound_nl_authorization_proof(claims, live_request),
            )

        assert exc_info.value.code == "llm_profile_dispatch_admission_not_established"
    finally:
        service.close()


def _registry_with_disabled_primary() -> ModelProfileRegistry:
    registry = ModelProfileRegistry()
    registry.register(_profile("primary", "https://gateway-a.example/v1", enabled=False))
    return registry
