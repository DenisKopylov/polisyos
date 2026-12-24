"""Resolve one NL model choice to an exact registered provider profile."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from polisyos.scientist import (
    normalize_provider_endpoint,
    provider_endpoint_fingerprint,
)

if TYPE_CHECKING:
    from polisyos.core.contracts import NaturalLanguageRunRequest
    from polisyos.scientist import GatewayLLMConfig
    from polisyos.scientist.orchestration.llm.profiles import (
        ModelProfile,
        ModelProfileRegistry,
    )


SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY = "_policyos_selected_llm_profile_registry"


@dataclass(frozen=True, slots=True)
class SelectedLLMProfile:
    """Persist only the non-secret facts that identify a selected profile."""

    profile_id: str
    provider: str
    model_id: str
    base_url: str
    profile_fingerprint: str
    endpoint_fingerprint: str
    selection_fingerprint: str

    def as_payload(self) -> dict[str, str]:
        """Return the strict, non-secret selection record used in queued jobs."""
        return {
            "profile_id": self.profile_id,
            "provider": self.provider,
            "model_id": self.model_id,
            "base_url": self.base_url,
            "profile_fingerprint": self.profile_fingerprint,
            "endpoint_fingerprint": self.endpoint_fingerprint,
            "selection_fingerprint": self.selection_fingerprint,
        }


def _profile_selection_fingerprint(profile: ModelProfile) -> str:
    payload = json.dumps(
        {
            "schema_version": "polisyos.runtime.selected_llm_profile.v1",
            "profile": profile.model_dump(mode="json"),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def selected_llm_profile_from_model(profile: ModelProfile) -> SelectedLLMProfile:
    """Bind an enabled registry profile to its model, endpoint and full registry content."""
    if not profile.enabled or profile.profile_id != profile.profile_id.strip():
        raise ValueError("llm_profile_not_enabled")
    try:
        endpoint = provider_endpoint_fingerprint(profile.base_url)
    except ValueError as exc:
        raise ValueError("llm_profile_endpoint_invalid") from exc
    return SelectedLLMProfile(
        profile_id=profile.profile_id,
        provider=profile.provider,
        model_id=profile.model_id,
        base_url=normalize_provider_endpoint(profile.base_url),
        profile_fingerprint=profile.verification_fingerprint,
        endpoint_fingerprint=endpoint,
        selection_fingerprint=_profile_selection_fingerprint(profile),
    )


def resolve_nl_profile_selection(
    request: NaturalLanguageRunRequest,
    registry: ModelProfileRegistry,
) -> tuple[SelectedLLMProfile | None, list[str]]:
    """Resolve and cross-check an explicit profile choice before job admission."""
    if request.llm_profile_ids is not None:
        profile_id = request.llm_profile_ids[0]
        profile = registry.get(profile_id)
        if profile is None or profile.profile_id != profile_id or not profile.enabled:
            raise ValueError("llm_profile_unavailable")
        selected = selected_llm_profile_from_model(profile)
        if request.llm_model is not None and request.llm_model != selected.model_id:
            raise ValueError("llm_profile_model_mismatch")
        if request.llm_models is not None and request.llm_models != [selected.model_id]:
            raise ValueError("llm_profile_models_mismatch")
        return selected, [selected.model_id]

    requested = list(dict.fromkeys([*(request.llm_models or [])]))
    if request.llm_model is not None and request.llm_model not in requested:
        requested.insert(0, request.llm_model)
    for model_id in requested:
        profiles = [
            profile
            for profile in registry.list_all()
            if profile.enabled and profile.model_id == model_id
        ]
        routes = {
            (
                profile.provider,
                provider_endpoint_fingerprint(profile.base_url),
                profile.preset_id,
                json.dumps(profile.provider_plugins, sort_keys=True, separators=(",", ":")),
            )
            for profile in profiles
        }
        if len(routes) > 1:
            raise ValueError("llm_profile_selection_required")
    return None, requested


def verify_selected_profile_payload(
    raw: object,
    registry: ModelProfileRegistry,
    *,
    model_id: str,
) -> tuple[SelectedLLMProfile, ModelProfile]:
    """Reopen a queued selection against current registry content before execution."""
    if not isinstance(raw, dict) or set(raw) != {
        "profile_id",
        "provider",
        "model_id",
        "base_url",
        "profile_fingerprint",
        "endpoint_fingerprint",
        "selection_fingerprint",
    }:
        raise ValueError("llm_profile_selection_record_invalid")
    profile_id = raw.get("profile_id")
    profile = registry.get(profile_id) if isinstance(profile_id, str) else None
    if profile is None:
        raise ValueError("llm_profile_unavailable")
    selected = selected_llm_profile_from_model(profile)
    if raw != selected.as_payload() or selected.model_id != model_id:
        raise ValueError("llm_profile_selection_stale")
    return selected, profile


def gateway_config_for_selected_profile(
    selected: SelectedLLMProfile,
    profile: ModelProfile,
    config: GatewayLLMConfig | None,
    *,
    profile_registry: ModelProfileRegistry | None = None,
) -> GatewayLLMConfig:
    """Pin the current gateway secret to the selected, already configured endpoint."""
    if config is None:
        raise ValueError("llm_profile_gateway_credentials_unavailable")
    try:
        configured_endpoint = provider_endpoint_fingerprint(config.base_url)
    except ValueError as exc:
        raise ValueError("llm_profile_gateway_recipient_mismatch") from exc
    if configured_endpoint != selected.endpoint_fingerprint:
        raise ValueError("llm_profile_gateway_recipient_mismatch")
    if config.default_provider not in {None, selected.provider}:
        raise ValueError("llm_profile_gateway_provider_mismatch")
    if profile.provider_plugins not in ([], [{"id": "privacy-sanitization"}]):
        raise ValueError("llm_profile_gateway_plugins_not_supported")
    plugin_enabled = profile.provider_plugins == [{"id": "privacy-sanitization"}]
    if config.enable_privacy_sanitization_plugin != plugin_enabled:
        raise ValueError("llm_profile_gateway_plugins_not_supported")
    resolved = replace(
        config,
        base_url=selected.base_url,
        default_provider=selected.provider,
        default_preset=profile.preset_id,
        fallback_urls=(),
        max_retries=0,
        cache_ttl_s=0,
        cache_maxsize=0,
        capture_prompt=False,
        profile_registry=profile_registry,
    )
    return resolved


__all__ = [
    "SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY",
    "SelectedLLMProfile",
    "gateway_config_for_selected_profile",
    "resolve_nl_profile_selection",
    "selected_llm_profile_from_model",
    "verify_selected_profile_payload",
]
