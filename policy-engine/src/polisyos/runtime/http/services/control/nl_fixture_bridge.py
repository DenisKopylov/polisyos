"""Bind isolated local NL rehearsals to the actual worker and gateway calls."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from polisyos.common.producer_request import ProducerRequestBinding, owned_producer_request_context
from polisyos.core.llm import LLMSettlementOwnershipError
from polisyos.scientist import create_traced_gateway_client

from .nl_local_dispatch import (
    _FIXTURE_API_KEY,
    LocalNLAuthenticatedJob,
    LocalNLDispatchAdmission,
    LocalNLPreparedOperation,
    _CompilerKind,
    _is_numeric_loopback_endpoint,
    _N4Kind,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from polisyos.runtime.quality.design_problem import DesignProblem
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationChildSelectionV1,
        GenericCycleSimulationContextHandoffV1,
    )
    from polisyos.scientist import GatewayDispatch, GatewayLLMConfig

    from .selected_llm_profile import SelectedLLMProfile

LOCAL_FIXTURE_CONTEXT = "_policyos_local_fixture_job"


@dataclass(frozen=True, slots=True)
class LocalNLFixtureIssuer:
    """Server-only handler scoped to an explicit finite set of synthetic questions."""

    profile_id: str
    model_id: str
    endpoint: str
    config: GatewayLLMConfig
    questions: tuple[str, ...]
    issue: Callable[
        [LocalNLAuthenticatedJob, LocalNLPreparedOperation, str | None, str | None],
        LocalNLDispatchAdmission,
    ]
    # Optional server-issued digests of one root and its complete child family.
    # Never populated from a request or inferred from a model response.
    simulation_profile_hashes: tuple[str, ...] | None = None
    simulation_candidate_intent: str | None = None
    # An app-configured candidate scenario profile is a separate root-only lane.
    # It grants no generic N4 profile family or child simulation permission.
    candidate_simulation_profile_config_ref: str | None = None
    candidate_simulation_profile_content_hash: str | None = None
    candidate_simulation_profile_selection_ref: str | None = None
    candidate_simulation_profile_is_current: Callable[[], bool] | None = None
    verify_complete: Callable[[LocalNLAuthenticatedJob], None] | None = None


def _with_current_simulation(
    admission: LocalNLDispatchAdmission, require_current: Callable[[], None]
) -> LocalNLDispatchAdmission:
    """Reopen the worker lease and budget inside the actual body-write fence."""

    @contextmanager
    def dispatch_fence(dispatch: GatewayDispatch) -> Iterator[None]:
        with admission.dispatch_admission(dispatch):
            try:
                require_current()
            except ValueError as exc:
                # The transport preserves ownership refusals across aiohttp wrapping.
                raise LLMSettlementOwnershipError("nl_local_fixture_simulation_expired") from exc
            yield

    return replace(admission, dispatch_admission=dispatch_fence)


def local_fixture_issuer(
    service: object,
    selected: SelectedLLMProfile,
    *,
    profile: str,
    question: object,
) -> LocalNLFixtureIssuer | None:
    """Require explicit on-server registration at both launch and worker admission."""
    issuer = getattr(service, "_local_nl_fixture", None)
    config = getattr(issuer, "config", None)
    candidate_profile_binding = (
        getattr(issuer, "candidate_simulation_profile_config_ref", None),
        getattr(issuer, "candidate_simulation_profile_content_hash", None),
        getattr(issuer, "candidate_simulation_profile_selection_ref", None),
    )
    candidate_profile_is_current = getattr(issuer, "candidate_simulation_profile_is_current", None)
    candidate_profile_fields_present = tuple(
        value is not None for value in candidate_profile_binding
    )
    candidate_profile_binding_valid = (
        not any(candidate_profile_fields_present) and candidate_profile_is_current is None
    ) or (
        all(candidate_profile_fields_present)
        and callable(candidate_profile_is_current)
        and getattr(issuer, "simulation_profile_hashes", None) is None
        and getattr(issuer, "simulation_candidate_intent", None) is None
    )
    candidate_profile_current = not all(candidate_profile_fields_present)
    if candidate_profile_binding_valid and all(candidate_profile_fields_present):
        try:
            candidate_profile_current = candidate_profile_is_current() is True
        except (OSError, RuntimeError, TypeError, ValueError):
            candidate_profile_current = False
    if (
        type(issuer) is not LocalNLFixtureIssuer
        or not candidate_profile_binding_valid
        or not candidate_profile_current
        or config is None
        or profile != "dev"
        or selected.provider != "controlled_local_gateway"
        or selected.profile_id != issuer.profile_id
        or selected.model_id != issuer.model_id
        or selected.base_url != issuer.endpoint
        or config.base_url != issuer.endpoint
        or not _is_numeric_loopback_endpoint(issuer.endpoint)
        or config.api_key != _FIXTURE_API_KEY
        or config.default_provider != selected.provider
        or config.default_preset is not None
        or config._plugins()
        or config.fallback_urls
        or config.max_retries
        or config.capture_prompt
        or config.cache_ttl_s
        or config.cache_maxsize
        or type(question) is not str
        or not question
        or type(issuer.questions) is not tuple
        or question not in issuer.questions
        or not callable(issuer.issue)
    ):
        return None
    return issuer


@dataclass(frozen=True, slots=True)
class LocalNLFixtureJob:
    """Ephemeral worker identity and original input, excluded from all prompts."""

    issuer: LocalNLFixtureIssuer
    authenticated: LocalNLAuthenticatedJob
    question: str


@dataclass(frozen=True, slots=True)
class LocalNLFixtureClient:
    """Request a separate permission after the actual producer has prepared each call."""

    n4_completion_token_limit = 8192
    n4_response_healing_allowed = False

    job: LocalNLFixtureJob
    config: GatewayLLMConfig
    profile: Mapping[str, object]
    client_options: Mapping[str, Any]
    compiler: bool
    n4_subject_ref: str | None = None
    require_current_simulation: Callable[[], None] | None = None
    simulation_profile_content_hash: str | None = None
    simulation_candidate_intent: str | None = None

    def _config(self) -> GatewayLLMConfig:
        issuer = self.job.issuer
        if (
            self.config.base_url != issuer.endpoint
            or self.config.api_key != _FIXTURE_API_KEY
            or self.config.default_provider != "controlled_local_gateway"
            or not _is_numeric_loopback_endpoint(issuer.endpoint)
            or self.profile.get("profile_id") != issuer.profile_id
            or self.profile.get("model_id") != issuer.model_id
            or self.job.question not in issuer.questions
            or self.config.fallback_urls
            or self.config.default_preset is not None
            or self.config._plugins()
        ):
            raise LLMSettlementOwnershipError("nl_local_fixture_route_changed")
        return replace(self.config, enable_prompt_sanitizer=False)

    async def list_model_ids(self, *, timeout: float | None = None) -> list[str]:
        """Check the actual local /models route without submitting prompt data."""
        from .nl_pipeline import _close_llm_client

        client = create_traced_gateway_client(
            model_name=self.job.issuer.model_id, config=self._config(), allow_simulation=False
        )
        if client is None:
            raise LLMSettlementOwnershipError("nl_local_fixture_preflight_missing")
        try:
            return await client.list_model_ids(timeout=timeout)
        finally:
            await _close_llm_client(client)

    async def generate(self, **request: object) -> object:
        """Preserve the native provider scope, per-call cap, and durable producer audit."""
        from .nl_pipeline import _close_llm_client, _selected_dispatch_kwargs

        config = self._config()
        issuer = self.job.issuer
        binding = None
        if not self.compiler:
            owner = owned_producer_request_context(request)
            if self.n4_subject_ref is not None and owner["subject_ref"] != self.n4_subject_ref:
                raise LLMSettlementOwnershipError("nl_local_fixture_n4_subject_mismatch")
            binding = ProducerRequestBinding(
                owner["subject_ref"], owner["model_id"], owner["producer_id"]
            )
        wire = config._completion_bytes(issuer.model_id, request)
        kind = _CompilerKind if self.compiler else _N4Kind
        op = LocalNLPreparedOperation(
            operation_id=f"{self.job.authenticated.job_id}:{sha256(wire).hexdigest()}",
            operation_kind=kind,
            raw_input=self.job.question.encode("utf-8"),
            wire_payload=wire,
            n4_binding=binding,
        )
        recheck = None
        has_candidate_root_profile = issuer.candidate_simulation_profile_config_ref is not None
        requires_simulation_recheck = not self.compiler and (
            has_candidate_root_profile or issuer.simulation_profile_hashes is not None
        )
        if requires_simulation_recheck:
            candidate_profile_current = True
            if has_candidate_root_profile:
                try:
                    candidate_profile_current = (
                        issuer.candidate_simulation_profile_is_current is not None
                        and issuer.candidate_simulation_profile_is_current() is True
                    )
                except (OSError, RuntimeError, TypeError, ValueError):
                    candidate_profile_current = False
            if (
                self.n4_subject_ref is None
                or self.require_current_simulation is None
                or self.simulation_profile_content_hash is None
                or (
                    has_candidate_root_profile
                    and (
                        self.simulation_profile_content_hash
                        != issuer.candidate_simulation_profile_content_hash
                        or self.simulation_candidate_intent is not None
                        or not candidate_profile_current
                    )
                )
                or (
                    not has_candidate_root_profile
                    and self.simulation_candidate_intent != issuer.simulation_candidate_intent
                )
            ):
                raise LLMSettlementOwnershipError("nl_local_fixture_simulation_unbound")
            recheck = self.require_current_simulation
            recheck()
        admission = issuer.issue(
            self.job.authenticated,
            op,
            self.simulation_profile_content_hash,
            self.simulation_candidate_intent,
        )
        if (
            type(admission) is not LocalNLDispatchAdmission
            or admission.producer_operation_binding.operation_id != op.operation_id
            or admission.producer_operation_binding.operation_ref.kind != kind
            or admission.gateway_config.base_url != issuer.endpoint
            or admission.gateway_config.profile_registry is not config.profile_registry
            or admission.gateway_config._completion_bytes(issuer.model_id, request) != wire
        ):
            raise LLMSettlementOwnershipError("nl_local_fixture_admission_mismatch")
        if recheck is not None:
            admission = _with_current_simulation(admission, recheck)
        dispatch = _selected_dispatch_kwargs(
            context={
                "_policyos_selected_llm_profile": self.profile,
                "_policyos_selected_llm_dispatch": admission.owner_context(),
            },
            config=admission.gateway_config,
        )
        client = create_traced_gateway_client(
            model_name=issuer.model_id,
            config=admission.gateway_config,
            **dispatch,
            **self.client_options,
        )
        if client is None:
            raise LLMSettlementOwnershipError("nl_local_fixture_client_missing")
        try:
            return await client.generate(**request)
        finally:
            await _close_llm_client(client)


def rebind_local_n4_fixture_child_client(
    client: object,
    *,
    previous_problem_ref: str,
    problem: DesignProblem,
    handoff: GenericCycleSimulationContextHandoffV1,
    child_selection: GenericCycleSimulationChildSelectionV1,
) -> object:
    """Return a fixture client for the owner-reissued child under the same lease."""
    from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref
    from polisyos.runtime.quality.design_problem import DesignProblem as _DesignProblem
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationChildSelectionV1 as _ChildSelection,
    )
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationContextHandoffV1 as _Handoff,
    )

    if (
        type(client) is not LocalNLFixtureClient
        or type(problem) is not _DesignProblem
        or type(handoff) is not _Handoff
        or type(child_selection) is not _ChildSelection
    ):
        raise ValueError("nl_local_fixture_revision_binding_untyped")
    authenticated = client.job.authenticated
    issuer = client.job.issuer
    revised_problem_ref = cycle_job_design_problem_ref(problem)
    profile_hashes = issuer.simulation_profile_hashes
    if (
        not isinstance(previous_problem_ref, str)
        or previous_problem_ref == revised_problem_ref
        or client.n4_subject_ref != previous_problem_ref
        or child_selection.problem != problem
        or child_selection.full_child_problem_ref != revised_problem_ref
        or child_selection.profile_selection_ref != handoff.profile.profile_selection_ref
        or child_selection.n4_child_profile_family_ref != handoff.n4_child_profile_family_ref
        or handoff.profile.profile_selection_kind != "n4_candidate_child"
        or handoff.context.design_problem_ref != revised_problem_ref
        or (
            handoff.job_id,
            handoff.run_id,
            handoff.tenant_id,
            handoff.cell_id,
        )
        != (
            authenticated.job_id,
            authenticated.run_id,
            authenticated.tenant_id,
            authenticated.cell_id,
        )
        or type(profile_hashes) is not tuple
        or len(profile_hashes) < 2
        or client.simulation_profile_content_hash not in profile_hashes[1:]
        or handoff.profile.content_hash != client.simulation_profile_content_hash
        or handoff.profile.content_hash not in profile_hashes[1:]
        or client.simulation_candidate_intent != issuer.simulation_candidate_intent
    ):
        raise ValueError("nl_local_fixture_revision_binding_mismatch")
    return replace(client, n4_subject_ref=revised_problem_ref)
