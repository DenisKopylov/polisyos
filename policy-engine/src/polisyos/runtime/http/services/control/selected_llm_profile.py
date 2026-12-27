"""Resolve NL model choices to exact registered provider profiles."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from polisyos.scientist import (
    normalize_provider_endpoint,
    provider_endpoint_fingerprint,
)

if TYPE_CHECKING:
    from polisyos.core.contracts import NaturalLanguageRunRequest
    from polisyos.scientist import (
        GatewayLLMConfig,
        ModelProfile,
        ModelProfileRegistry,
    )


SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY = "_policyos_selected_llm_profile_registry"
RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY = "_policyos_retained_user_llm_profile_choice"
AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY = "_policyos_authorized_nl_request_snapshot"
SELECTED_LLM_PROFILE_DISPATCH_CONTEXT_KEY = "_policyos_selected_llm_profile_dispatches"


def require_single_nl_profile_selection(profile_count: int) -> None:
    """Refuse profile families until the public NL runner can consume them end to end."""
    if type(profile_count) is not int or profile_count < 0:
        raise ValueError("llm_profile_selection_count_invalid")
    if profile_count > 1:
        raise ValueError("llm_multi_profile_comparison_not_orchestrated")


def require_supported_control_nl_job_profile_family(payload: Mapping[str, object]) -> None:
    """Reject a stale queued family before any NL attempt setup or dispatch."""
    selected_profiles = payload.get("selected_llm_profiles")
    if selected_profiles is not None:
        raise ValueError("llm_multi_profile_comparison_not_orchestrated")
    snapshot = payload.get("nl_request_snapshot")
    snapshot_request = snapshot.get("request") if isinstance(snapshot, Mapping) else None
    profile_ids: object = None
    if isinstance(snapshot_request, Mapping):
        profile_ids = snapshot_request.get("llm_profile_ids")
    if isinstance(profile_ids, list):
        require_single_nl_profile_selection(len(profile_ids))
    normalized_models = (
        snapshot.get("normalized_llm_models") if isinstance(snapshot, Mapping) else None
    )
    if isinstance(normalized_models, list):
        require_single_nl_profile_selection(len(normalized_models))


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


@dataclass(frozen=True, slots=True)
class RetainedUserLLMProfileChoice:
    """Bind a profile to the full admitted request without conveying its contents.

    The snapshot payload here is the worker's dispatch commitment. The full
    request, including any receipt used for replay, stays on the control job.
    """

    selected: SelectedLLMProfile
    request_profile_id: str
    request_model_id: str
    request_snapshot_payload: str
    request_snapshot_fingerprint: str

    def matches(
        self,
        raw: object,
        *,
        model_id: str,
        request_snapshot_payload: object,
    ) -> bool:
        """Check the dispatch choice against the independently retained request snapshot."""
        if type(request_snapshot_payload) is not str:
            return False
        current_fingerprint = (
            "sha256:" + hashlib.sha256(request_snapshot_payload.encode("utf-8")).hexdigest()
        )
        return (
            type(raw) is dict
            and raw == self.selected.as_payload()
            and self.request_profile_id == self.selected.profile_id
            and self.request_model_id == self.selected.model_id == model_id
            and request_snapshot_payload == self.request_snapshot_payload
            and current_fingerprint == self.request_snapshot_fingerprint
        )


def retain_user_llm_profile_choice(
    selected: SelectedLLMProfile,
    request_snapshot: Mapping[str, object],
) -> RetainedUserLLMProfileChoice:
    """Bind one resolved selection to its exact entry in the authorized request snapshot."""
    request = request_snapshot.get("request")
    profile_ids = request.get("llm_profile_ids") if isinstance(request, Mapping) else None
    normalized_models = request_snapshot.get("normalized_llm_models")
    if (
        type(profile_ids) is not list
        or not isinstance(profile_ids, list)
        or selected.profile_id not in profile_ids
        or len(profile_ids) != len(set(profile_ids))
        or type(normalized_models) is not list
        or len(normalized_models) != len(profile_ids)
        or normalized_models[profile_ids.index(selected.profile_id)] != selected.model_id
    ):
        raise ValueError("llm_profile_selection_request_snapshot_mismatch")
    try:
        canonical_request = json.dumps(
            dict(request_snapshot),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("llm_profile_selection_request_snapshot_invalid") from exc
    # Bind every request field, including unknown future worker-only fields.
    # Never copy the request body into either compiler-side dispatch slot.
    snapshot_payload = json.dumps(
        {
            "schema_version": "polisyos.runtime.nl_dispatch_binding.v1",
            "request_sha256": hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            "selection_fingerprint": selected.selection_fingerprint,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return RetainedUserLLMProfileChoice(
        selected=selected,
        request_profile_id=selected.profile_id,
        request_model_id=selected.model_id,
        request_snapshot_payload=snapshot_payload,
        request_snapshot_fingerprint=(
            "sha256:" + hashlib.sha256(snapshot_payload.encode("utf-8")).hexdigest()
        ),
    )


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
    selections, requested = resolve_nl_profile_selections(request, registry)
    if selections:
        if len(selections) != 1:
            raise ValueError("llm_profile_selection_requires_multi_consumer")
        return selections[0], requested
    return None, requested


def resolve_nl_profile_selections(
    request: NaturalLanguageRunRequest,
    registry: ModelProfileRegistry,
) -> tuple[list[SelectedLLMProfile], list[str]]:
    """Resolve each explicit profile and preserve exact request order and model binding."""
    if request.llm_profile_ids is not None:
        profile_ids = request.llm_profile_ids
        if not profile_ids or len(profile_ids) > 3 or len(profile_ids) != len(set(profile_ids)):
            raise ValueError("llm_profile_selection_invalid")
        selected_profiles: list[SelectedLLMProfile] = []
        for profile_id in profile_ids:
            profile = registry.get(profile_id)
            if profile is None or profile.profile_id != profile_id or not profile.enabled:
                raise ValueError("llm_profile_unavailable")
            selected_profiles.append(selected_llm_profile_from_model(profile))
        model_ids = [selected.model_id for selected in selected_profiles]
        if len(model_ids) != len(set(model_ids)):
            raise ValueError("llm_profile_models_mismatch")
        if request.llm_model is not None and request.llm_model != model_ids[0]:
            raise ValueError("llm_profile_model_mismatch")
        if request.llm_models is not None and request.llm_models != model_ids:
            raise ValueError("llm_profile_models_mismatch")
        return selected_profiles, model_ids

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
    return [], requested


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
    try:
        current_selection = selected_llm_profile_from_model(profile)
    except ValueError as exc:
        raise ValueError("llm_profile_gateway_profile_mismatch") from exc
    if selected != current_selection:
        raise ValueError("llm_profile_gateway_profile_mismatch")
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
    "AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY",
    "RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY",
    "SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY",
    "RetainedUserLLMProfileChoice",
    "SelectedLLMProfile",
    "gateway_config_for_selected_profile",
    "resolve_nl_profile_selection",
    "retain_user_llm_profile_choice",
    "selected_llm_profile_from_model",
    "verify_selected_profile_payload",
]
