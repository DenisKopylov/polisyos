"""Prepare and verify bounded model calls for a scoped framing candidate."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from contextlib import AbstractContextManager

    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
    from polisyos.core.contracts import SelectedArtifactRef
    from polisyos.core.security import AccessScope
    from polisyos.fabric.ingestion.source_rights import SourceRightsJournal, SourceUseRequest
    from polisyos.runtime.quality.framing_case import FramingCaseContext
    from polisyos.scientist.orchestration.engine import FileBudgetLedger
    from polisyos.scientist.orchestration.llm.dispatch_budget import GatewayRouteTariff
    from polisyos.scientist.orchestration.llm.factory import GatewayLLMConfig
    from polisyos.scientist.orchestration.llm.fallback_router import GatewayDispatch

from polisyos.runtime.quality.design_problem import DesignProblem, DesignProblemAuthorityError

from .nl_pipeline import (
    prepare_design_problem_compiler_request,
    read_design_problem_compiler_response,
)


def framing_compiler_context(*, question: str, language: str) -> dict[str, object]:
    """Return the same undeclared scope for local and provider candidate compilation."""
    return {
        "framing_preview": True,
        "language": language,
        "jurisdiction": "unspecified",
        "policy_time": "unspecified",
        "data_time": "unspecified",
        "desired_outcome": question,
        "target_population": "Unspecified",
        "proposed_intervention": "Unspecified candidate",
    }


@dataclass(frozen=True, slots=True)
class PreparedFramingCompiler:
    """Exact compiler arguments produced before any provider call."""

    question: str
    language: str
    model: str
    arguments: dict[str, Any]


async def prepare_framing_compiler_request(
    *, question: str, language: str, model: str
) -> PreparedFramingCompiler:
    """Build the canonical compiler body without sending the input anywhere."""
    return PreparedFramingCompiler(
        question,
        language,
        model,
        prepare_design_problem_compiler_request(
            nl_request=question,
            context=framing_compiler_context(question=question, language=language),
        ),
    )


def _read_framing_compiler_response(
    prepared: PreparedFramingCompiler, response: object, *, config: GatewayLLMConfig | None = None
) -> DesignProblem:
    """Validate a complete, single compiler tool result as a candidate only."""
    raw = getattr(response, "raw", None)
    choices = raw.get("choices") if isinstance(raw, dict) else None
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise DesignProblemAuthorityError("framing_compiler_response_choice_invalid")
    reason = choices[0].get("finish_reason")
    calls = getattr(response, "tool_calls", None)
    choice = prepared.arguments.get("tool_choice")
    named = {"type": "function", "function": {"name": "emit_design_problem"}}
    complete = reason == "tool_calls"
    content = getattr(response, "content", None)
    if reason == "stop" and config is not None and isinstance(content, str):
        complete = config.is_complete_tool_finish(
            model=prepared.model,
            tool_choice=choice,
            content=content,
            expected_name="emit_design_problem",
            finish_reason=reason,
        )
    if (
        not complete
        or getattr(response, "model", None) != prepared.model
        or choice != named
        or not isinstance(calls, list)
        or len(calls) != 1
        or getattr(calls[0], "name", None) != "emit_design_problem"
        or not isinstance(getattr(calls[0], "id", None), str)
        or not calls[0].id.strip()
        or not isinstance(getattr(calls[0], "arguments", None), dict)
        or getattr(calls[0], "error_envelope", None) is not None
    ):
        raise DesignProblemAuthorityError("framing_compiler_response_incomplete")

    problem = read_design_problem_compiler_response(
        response=response,
        nl_request=prepared.question,
        context=framing_compiler_context(question=prepared.question, language=prepared.language),
    )
    region = problem.jurisdiction_time.region.strip()
    if region.casefold() not in {"unspecified", "unknown"} and (
        region.casefold() not in prepared.question.casefold()
    ):
        raise DesignProblemAuthorityError("framing_compiler_unstated_geography")
    # The model never appoints an authority for the human candidate.
    from polisyos.runtime.quality.design_problem import AuthorityProfile

    return problem.model_copy(
        update={
            "authority_profile": AuthorityProfile(
                requester_authority="authenticated_candidate_frame_author",
                requested_authority_level="research",
                mandate="candidate interpretation only",
                authority_refs=[],
            )
        }
    )


async def read_framing_compiler_response(
    prepared: PreparedFramingCompiler, response: object, *, config: GatewayLLMConfig | None = None
) -> DesignProblem:
    """Apply the canonical compiler consumer to a captured provider response."""
    return _read_framing_compiler_response(prepared, response, config=config)


# These artifacts carry only the selected operation and its observed candidate.
_OPERATION_KIND = "runtime.framing.compiler.operation.v1"
_INPUT_KIND = "runtime.framing.compiler.input.v1"
_PERMISSION_KIND = "runtime.framing.compiler.permission.v1"
_SCHEMA_KIND = "runtime.framing.compiler.schema.v1"
_CONSUMER_KIND = "runtime.framing.compiler.consumer.v1"
_EVIDENCE_KIND = "runtime.framing.compiler.evidence.v1"


@dataclass(frozen=True, slots=True)
class FramingLiveProfile:
    """One server-installed source grant, model recipient, and bounded route.

    Installing the profile selects one actor and one exact question source. The
    holder grant and the route budget must already exist independently.
    """

    cas: FileSystemCAS
    rights: SourceRightsJournal
    scope: AccessScope
    source: SourceUseRequest
    gateway: GatewayLLMConfig
    profile_id: str
    tariff: GatewayRouteTariff
    ledger: FileBudgetLedger
    budget_key: str
    case_id: str
    functional_probe_key: str | None = None

    def __post_init__(self) -> None:
        """Refuse profiles that could silently substitute a route or budget."""
        from polisyos.core.artifacts import FileSystemCAS
        from polisyos.core.security import AccessScope
        from polisyos.fabric.ingestion.source_rights import SourceRightsJournal, SourceUseRequest
        from polisyos.scientist.orchestration.engine import FileBudgetLedger
        from polisyos.scientist.orchestration.llm.dispatch_budget import GatewayRouteTariff
        from polisyos.scientist.orchestration.llm.factory import GatewayLLMConfig

        if (
            type(self.cas) is not FileSystemCAS
            or type(self.rights) is not SourceRightsJournal
            or type(self.scope) is not AccessScope
            or type(self.source) is not SourceUseRequest
            or type(self.gateway) is not GatewayLLMConfig
            or type(self.tariff) is not GatewayRouteTariff
            or type(self.ledger) is not FileBudgetLedger
            or self.scope.principal_type != "user"
            or not self.scope.tenant_id
            or not self.scope.cell_id
            or not self.scope.user_sub
            or not self.case_id
            or not self.budget_key
            or self.gateway.capture_prompt
            or self.gateway.enable_prompt_sanitizer
            or self.gateway.fallback_urls
            or self.gateway.max_retries != 0
            or not self.gateway.default_provider
            or self.gateway.default_preset is not None
            or self.gateway._plugins()
            or self.tariff.provider_route != self.gateway.base_url
            or not self.tariff.tools_allowed
        ):
            raise ValueError("framing_live_profile_invalid")
        profile = self.gateway._selected_profile(self.profile_id)
        if profile.model_id != self.tariff.model:
            raise ValueError("framing_live_model_mismatch")
        self.gateway.profile_fingerprints(self.profile_id)
        limits = self.ledger.snapshot().state.limits
        if self.budget_key not in limits or limits[self.budget_key].max_usd is None:
            raise ValueError("framing_live_budget_missing")

    def matches(self, *, tenant: str, cell: str, subject: str, case_id: str) -> bool:
        """Match a request to the independently installed owner and exact case."""
        return (self.scope.tenant_id, self.scope.cell_id, self.scope.user_sub, self.case_id) == (
            tenant,
            cell,
            subject,
            case_id,
        )

    def _permission(self, question: str) -> dict[str, object]:
        import hashlib

        from polisyos.fabric.ingestion.source_rights import SourceUseRequest

        head = self.rights.current_head(self.source.grant_id)
        grant = head.grant
        recipient = self.rights.model_recipient(
            provider=self.gateway.default_provider,
            model=self.tariff.model,
            url=self.gateway.base_url,
        )
        if (
            head.status != "current"
            or not grant.recipient.matches(self.scope)
            or any(
                getattr(grant, key) != getattr(self.source, key)
                for key in SourceUseRequest.model_fields
            )
            or self.source.source_sha256
            != "sha256:" + hashlib.sha256(question.encode()).hexdigest()
            or not {"read", "model", "derive", "release"}.issubset(grant.effects)
            or recipient not in grant.model_recipients
        ):
            raise DesignProblemAuthorityError("framing_live_source_or_recipient_not_admitted")
        return {
            "grant_id": self.source.grant_id,
            "grant_event_sha256": head.grant_event_sha256,
            "current_event_sha256": head.current_event_sha256,
            "rights_revision": head.rights_revision,
            "source": self.source.model_dump(mode="json"),
            "model_recipient": recipient.model_dump(mode="json"),
        }

    @contextmanager
    def hold_delivery(self, question: str) -> Iterator[Callable[[], None]]:
        """Hold the exact holder permission through delivery of its candidate."""
        from polisyos.runtime.http.services.source_retirement import (
            SourceDeliveryFence,
            SourceDeliveryRefusedError,
        )

        try:
            self._permission(question)
            head = self.rights.current_head(self.source.grant_id)
            with self.rights.hold_source_currentness(
                (self.source.grant_id,),
                scope=self.scope,
                required_effects=("read", "derive", "release"),
                purpose=self.source.purpose,
                audience=self.source.audience,
            ):
                fence = SourceDeliveryFence(head.grant.expires_at)
                fence.require_current_time()
                yield fence.require_current_time
        except (LookupError, OSError, ValueError) as exc:
            raise SourceDeliveryRefusedError("framing_live_source_release_refused") from exc

    def _facts(
        self,
        *,
        question: str,
        language: str,
        parent: ArtifactRef | None,
        request_key: str,
        permission: dict[str, object],
    ) -> dict[str, object]:
        import hashlib

        return {
            "case_id": self.case_id,
            "tenant_id": self.scope.tenant_id,
            "cell_id": self.scope.cell_id,
            "actor_subject": self.scope.user_sub,
            "question_sha256": "sha256:" + hashlib.sha256(question.encode()).hexdigest(),
            "language": language,
            "parent_revision_ref": parent.model_dump(mode="json") if parent is not None else None,
            "request_key_sha256": hashlib.sha256(request_key.encode()).hexdigest(),
            "profile_id": self.profile_id,
            "model": self.tariff.model,
            "provider": self.gateway.default_provider,
            "endpoint": self.gateway.base_url,
            "grant_id": self.source.grant_id,
            "grant_event_sha256": permission["grant_event_sha256"],
            "authority": "candidate_unverified",
        }

    async def compile(
        self,
        *,
        question: str,
        language: str,
        parent: ArtifactRef | None,
        request_key: str,
        recipient_guard: Callable[[], AbstractContextManager[Callable[[], None]]],
    ) -> tuple[DesignProblem, SelectedArtifactRef, str]:
        """Dispatch one bounded turn and persist the actual event and response."""
        import hashlib
        import json
        from contextlib import contextmanager
        from dataclasses import asdict

        from polisyos.core.llm import (
            LLMProducerOperationBinding,
            LLMSettledResponse,
            producer_structured_response_digest,
            verify_producer_operation_binding,
        )
        from polisyos.scientist.orchestration.llm.dispatch_budget import GatewayRouteBudget
        from polisyos.scientist.orchestration.llm.factory import create_traced_gateway_client

        from .model_context import _put_binding_artifact

        permission = self._permission(question)
        prepared = await prepare_framing_compiler_request(
            question=question, language=language, model=self.tariff.model
        )
        if prepared.arguments["max_tokens"] > self.tariff.max_completion_tokens:
            raise DesignProblemAuthorityError("framing_live_completion_limit_insufficient")
        profile_fp, endpoint_fp = self.gateway.profile_fingerprints(self.profile_id)
        payload_sha = self.gateway.completion_input_sha256(
            model_name=self.tariff.model, request=prepared.arguments
        )
        facts = self._facts(
            question=question,
            language=language,
            parent=parent,
            request_key=request_key,
            permission=permission,
        )
        operation_id = (
            "framing:"
            + hashlib.sha256(
                json.dumps(
                    facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                ).encode()
            ).hexdigest()
        )
        store = self.cas.for_tenant(self.scope.tenant_id, self.scope.cell_id)

        def put(kind: str, payload: dict[str, object]) -> SelectedArtifactRef:
            return _put_binding_artifact(
                store=store,
                tenant=self.scope.tenant_id,
                cell=self.scope.cell_id,
                kind=kind,
                payload=payload,
            )

        binding = LLMProducerOperationBinding(
            operation_ref=put(_OPERATION_KIND, facts),
            input_refs=(put(_INPUT_KIND, {"source": self.source.model_dump(mode="json")}),),
            input_sha256=payload_sha,
            result_schema_ref=put(
                _SCHEMA_KIND,
                {
                    "tools": prepared.arguments["tools"],
                    "tool_choice": prepared.arguments["tool_choice"],
                },
            ),
            consumer_ref=put(
                _CONSUMER_KIND,
                {"consumer": "framing_compiler_candidate", "authority": "candidate_unverified"},
            ),
            permission_ref=put(_PERMISSION_KIND, permission),
            profile_id=self.profile_id,
            profile_fingerprint=profile_fp,
            endpoint_fingerprint=endpoint_fp,
            operation_id=operation_id,
            spend_identity=self.budget_key,
        )
        budget = GatewayRouteBudget(
            self.ledger,
            self.cas,
            self.tariff,
            self.budget_key,
            1,
            binding,
            functional_probe_key=self.functional_probe_key,
        )
        dispatched: list[GatewayDispatch] = []

        @contextmanager
        def fenced(dispatch: GatewayDispatch) -> Iterator[None]:
            if self._permission(question) != permission:
                raise DesignProblemAuthorityError("framing_live_permission_changed")
            recipient = self.rights.model_recipient(
                provider=dispatch.provider, model=dispatch.model, url=dispatch.url
            )
            with (
                recipient_guard() as check_recipient,
                self.rights.hold_model_dispatch_currentness(
                    (self.source.grant_id,),
                    scope=self.scope,
                    purpose=self.source.purpose,
                    audience=self.source.audience,
                    model_recipient=recipient,
                ),
            ):
                budget.read_admitted(dispatch.attempt_id, dispatch.payload_sha256)
                check_recipient()
                yield
                check_recipient()

        def admit(dispatch: GatewayDispatch) -> AbstractContextManager[None]:
            if (
                dispatched
                or not dispatch.primary
                or dispatch.url != self.gateway.base_url
                or dispatch.provider != self.gateway.default_provider
                or dispatch.model != self.tariff.model
                or dispatch.operation_binding != binding
                or "sha256:" + dispatch.payload_sha256 != payload_sha
                or not dispatch.requires_tools
                or dispatch.requires_response_format
            ):
                raise DesignProblemAuthorityError("framing_live_dispatch_scope_mismatch")
            dispatched.append(dispatch)
            return fenced(dispatch)

        client = create_traced_gateway_client(
            config=self.gateway,
            model_name=self.tariff.model,
            allow_simulation=False,
            producer_operation_binding=binding,
            route_budgets={self.gateway.base_url: budget},
            dispatch_admission=admit,
        )
        if client is None:
            raise DesignProblemAuthorityError("framing_live_gateway_missing")
        try:
            reply = await client.generate(**prepared.arguments)
        finally:
            await client.aclose()
        if type(reply) is not LLMSettledResponse or len(dispatched) != 1:
            raise DesignProblemAuthorityError("framing_live_producer_event_missing")
        event = reply.settlement.event
        verify_producer_operation_binding(event, binding)
        reason = reply.raw["choices"][0]["finish_reason"]
        if (
            event.kind != "provider"
            or event.model != self.tariff.model
            or event.provider != self.gateway.default_provider
            or event.physical_attempt_id != dispatched[0].attempt_id
            or event.physical_payload_sha256 != dispatched[0].payload_sha256
            or event.structured_response_digest is None
            or event.structured_response_digest
            != producer_structured_response_digest(reply.content, reply.tool_calls, reason)
            or reply.settlement.ack.payload_digest != event.payload_digest
            or reply.settlement.ack.event_id != event.event_id
        ):
            raise DesignProblemAuthorityError("framing_live_producer_event_mismatch")
        budget.read_admitted(event.physical_attempt_id, event.physical_payload_sha256)
        problem = _read_framing_compiler_response(prepared, reply, config=self.gateway)
        from polisyos.runtime.quality.framing_case import framing_compiler_output_sha256

        event_record = asdict(event)
        event_record["operation_binding"] = binding.model_dump(mode="json")
        event_record["amount"] = str(event.amount) if event.amount is not None else None
        evidence = {
            "facts": facts,
            "binding": binding.model_dump(mode="json"),
            "event": event_record,
            "event_payload_digest": event.payload_digest,
            "ack": asdict(reply.settlement.ack),
            "content": reply.content,
            "finish_reason": reason,
            "tool_calls": [asdict(call) for call in reply.tool_calls],
            "usage": asdict(reply.usage),
            "usage_basis": "provider_reported_unreconciled",
            "output_sha256": framing_compiler_output_sha256(problem),
            "billing": "unconfirmed",
        }
        if len(json.dumps(evidence, ensure_ascii=False).encode()) > 262144:
            raise DesignProblemAuthorityError("framing_live_evidence_size_exceeded")
        evidence_ref = put(_EVIDENCE_KIND, evidence)
        return problem, evidence_ref, payload_sha

    def verify_case(self, case: FramingCaseContext) -> None:
        """Reopen the selected route reservation, source grant, event, and candidate."""
        import hashlib
        import json
        import re
        from decimal import Decimal
        from types import SimpleNamespace

        from polisyos.core.contracts import SelectedArtifactRef
        from polisyos.core.llm import (
            LLMProducerEvent,
            LLMProducerOperationBinding,
            producer_structured_response_digest,
            verify_producer_operation_binding,
        )
        from polisyos.runtime.quality.framing_case import framing_compiler_output_sha256
        from polisyos.scientist.orchestration.llm.dispatch_budget import GatewayRouteBudget
        from polisyos.scientist.orchestration.llm.gateway_client import GatewayToolCall

        from .model_context import _read_binding_artifact

        if (
            case.producer_kind != "gateway"
            or case.billing_status != "unconfirmed"
            or case.compiler_live_evidence_ref is None
            or not self.matches(
                tenant=self.scope.tenant_id,
                cell=self.scope.cell_id,
                subject=case.compiler_actor_subject,
                case_id=case.case_id,
            )
            or case.compiler_model != self.tariff.model
        ):
            raise DesignProblemAuthorityError("framing_live_case_scope_mismatch")
        store = self.cas.for_tenant(self.scope.tenant_id, self.scope.cell_id)

        def read(ref: ArtifactRef | SelectedArtifactRef, kind: str) -> dict[str, object]:
            selected = SelectedArtifactRef.model_validate(ref, from_attributes=True)
            return _read_binding_artifact(
                store=store,
                ref=selected,
                kind=kind,
                tenant=self.scope.tenant_id,
                cell=self.scope.cell_id,
            )

        evidence = read(case.compiler_live_evidence_ref, _EVIDENCE_KIND)
        if (
            set(evidence)
            != {
                "facts",
                "binding",
                "event",
                "event_payload_digest",
                "ack",
                "content",
                "finish_reason",
                "tool_calls",
                "usage",
                "usage_basis",
                "output_sha256",
                "billing",
            }
            or evidence["billing"] != "unconfirmed"
            or evidence["usage_basis"] != "provider_reported_unreconciled"
        ):
            raise DesignProblemAuthorityError("framing_live_evidence_invalid")
        question = case.compiled_problem.nl_provenance.raw_request
        permission = self._permission(question)
        facts = evidence["facts"]
        if not isinstance(facts, dict):
            raise DesignProblemAuthorityError("framing_live_facts_invalid")
        key_sha = facts.get("request_key_sha256")
        if type(key_sha) is not str or re.fullmatch(r"[0-9a-f]{64}", key_sha) is None:
            raise DesignProblemAuthorityError("framing_live_request_key_invalid")
        expected = self._facts(
            question=question,
            language=case.compiler_language,
            parent=case.compiler_parent_revision_ref,
            request_key="",
            permission=permission,
        )
        expected["request_key_sha256"] = key_sha
        if facts != expected:
            raise DesignProblemAuthorityError("framing_live_facts_changed")
        binding = LLMProducerOperationBinding.model_validate_json(
            json.dumps(evidence["binding"], ensure_ascii=False)
        )
        prepared = PreparedFramingCompiler(
            question,
            case.compiler_language,
            self.tariff.model,
            prepare_design_problem_compiler_request(
                nl_request=question,
                context=framing_compiler_context(
                    question=question, language=case.compiler_language
                ),
            ),
        )
        operation_id = (
            "framing:"
            + hashlib.sha256(
                json.dumps(
                    facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                ).encode()
            ).hexdigest()
        )
        profile_fp, endpoint_fp = self.gateway.profile_fingerprints(self.profile_id)
        if (
            binding.operation_id != operation_id
            or binding.spend_identity != self.budget_key
            or binding.profile_id != self.profile_id
            or binding.profile_fingerprint != profile_fp
            or binding.endpoint_fingerprint != endpoint_fp
            or binding.input_sha256 != case.compiler_input_sha256
            or binding.input_sha256
            != self.gateway.completion_input_sha256(
                model_name=self.tariff.model, request=prepared.arguments
            )
            or len(binding.input_refs) != 1
            or read(binding.operation_ref, _OPERATION_KIND) != facts
            or read(binding.input_refs[0], _INPUT_KIND)
            != {"source": self.source.model_dump(mode="json")}
            or read(binding.permission_ref, _PERMISSION_KIND) != permission
            or read(binding.result_schema_ref, _SCHEMA_KIND)
            != {
                "tools": prepared.arguments["tools"],
                "tool_choice": prepared.arguments["tool_choice"],
            }
            or read(binding.consumer_ref, _CONSUMER_KIND)
            != {"consumer": "framing_compiler_candidate", "authority": "candidate_unverified"}
        ):
            raise DesignProblemAuthorityError("framing_live_binding_not_reconciled")
        event_data = evidence["event"]
        if not isinstance(event_data, dict) or event_data.get(
            "operation_binding"
        ) != binding.model_dump(mode="json"):
            raise DesignProblemAuthorityError("framing_live_event_binding_mismatch")
        event_data = dict(event_data)
        event_data["operation_binding"] = binding
        event_data["amount"] = (
            Decimal(event_data["amount"]) if event_data["amount"] is not None else None
        )
        event = LLMProducerEvent(**event_data)
        verify_producer_operation_binding(event, binding)
        calls = [GatewayToolCall(**item) for item in evidence["tool_calls"]]
        reply = SimpleNamespace(
            raw={"choices": [{"finish_reason": evidence["finish_reason"]}]},
            model=self.tariff.model,
            content=evidence["content"],
            tool_calls=calls,
        )
        ack = evidence["ack"]
        if (
            not isinstance(ack, dict)
            or ack.get("event_id") != event.event_id
            or ack.get("payload_digest") != event.payload_digest
            or evidence["event_payload_digest"] != event.payload_digest
            or event.kind != "provider"
            or event.model != self.tariff.model
            or event.provider != self.gateway.default_provider
            or event.physical_attempt_id is None
            or event.physical_payload_sha256 != binding.input_sha256.removeprefix("sha256:")
            or event.response_digest != hashlib.sha256(reply.content.encode()).hexdigest()
            or event.structured_response_digest is None
            or event.structured_response_digest
            != producer_structured_response_digest(reply.content, calls, evidence["finish_reason"])
        ):
            raise DesignProblemAuthorityError("framing_live_event_not_reconciled")
        budget = GatewayRouteBudget(self.ledger, self.cas, self.tariff, self.budget_key, 1, binding)
        budget.read_admitted(event.physical_attempt_id, event.physical_payload_sha256)
        problem = _read_framing_compiler_response(prepared, reply, config=self.gateway)
        if (
            problem != case.compiled_problem
            or evidence["output_sha256"] != framing_compiler_output_sha256(problem)
            or case.compiler_output_sha256 != evidence["output_sha256"]
        ):
            raise DesignProblemAuthorityError("framing_live_candidate_not_reconciled")
