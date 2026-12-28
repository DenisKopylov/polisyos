"""Compose separately metered context candidates over a declared source set.

The retained plan stores hashes of selected fragments, never their quotations.
Every read requires those exact selections and reopens each underlying candidate
and current source grant. Results remain unverified candidates.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from operator import index as integer_index
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.llm import (
    ContextOutputProfile,
    LLMProducerOperationBinding,
    LLMSettlementOwnershipError,
)
from polisyos.fabric import SourceAccessRefusal
from polisyos.runtime.http.services.control.model_context import (
    CANDIDATE_KIND,
    ContextCitation,
    ContextCompletionReading,
    ContextModelAudit,
    ContextSelection,
    ContextSourceSelection,
    _put_binding_artifact,
    _read_binding_artifact,
    _scope_identity,
    _selected_artifact_ref,
    prepare_context_operation_binding,
    produce_context_candidate,
    read_context_candidate,
)
from polisyos.runtime.http.services.source_retirement import (
    SourceDeliveryFence,
    SourceDeliveryRefusedError,
)
from polisyos.scientist import (
    BudgetLedgerComputeReservation,
    BudgetLedgerPhysicalAttemptPolicy,
    GatewayRouteBudget,
    SignedGatewayProviderReceipt,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.core.security import AccessScope
    from polisyos.fabric.ingestion import SourceRightsJournal
    from polisyos.scientist import GatewayLLMConfig

_PLAN_KIND = "runtime.model_context.window_plan.v1"
_RECEIPT_KIND = "runtime.model_context.window_receipt.v1"
_SET_KIND = "runtime.model_context.window_set.v1"
_Key = Annotated[str, Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:@-]*$")]
_Digest = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ContextWindowSource(_Contract):
    """One declared required fragment and its role in the case."""

    source_key: _Key
    requirement_id: _Key
    role: Literal["assertion", "exception", "objection"]
    selection: ContextSourceSelection


type ContextWindowSourceAccess = (
    tuple[ContextWindowSource, ...] | Callable[[str], ContextWindowSource]
)


class ContextWindowPage(_Contract):
    """Explicit output page in a fully revalidated declared source set."""

    start: int = Field(ge=0)
    limit: int = Field(ge=1)


class _SourceIndex(_Contract):
    source_key: _Key
    requirement_id: _Key
    role: Literal["assertion", "exception", "objection"]
    selection_sha256: _Digest
    quote_chars: int = Field(ge=1)


class _Plan(_Contract):
    schema_version: Literal["runtime.model_context.window_plan.v1"] = _PLAN_KIND
    tenant_id: str
    cell_id: str
    actor_subject: str
    case_id: str
    case_edition: str
    task_role: str
    audience: str
    question: str
    response_profile: ContextOutputProfile | Literal["concise"] | None
    max_context_chars: int = Field(ge=1)
    max_sources_per_window: int = Field(ge=1)
    max_completion_tokens: int = Field(ge=1)
    sources: tuple[_SourceIndex, ...] = Field(min_length=1)
    profile_id: str
    profile_fingerprint: str
    endpoint_fingerprint: str
    model: str
    provider: str
    url: str
    tariff_sha256: str
    budget_key: str
    functional_probe_key: str | None
    ledger_owner: tuple[str, str, str]
    ledger_resource: tuple[int, int, str, int, int]
    deadline_utc: AwareDatetime

    @model_validator(mode="after")
    def _unique_sources(self) -> _Plan:
        keys = [item.source_key for item in self.sources]
        if len(keys) != len(set(keys)):
            raise ValueError("context_windows_duplicate_source_key")
        return self


class _WindowReceipt(_Contract):
    schema_version: Literal["runtime.model_context.window_receipt.v1"] = _RECEIPT_KIND
    plan_ref: SelectedArtifactRef
    window_index: int = Field(ge=0)
    selection_sha256: _Digest
    binding: LLMProducerOperationBinding
    candidate_ref: SelectedArtifactRef


class _WindowSet(_Contract):
    schema_version: Literal["runtime.model_context.window_set.v1"] = _SET_KIND
    plan_ref: SelectedArtifactRef
    receipt_refs: tuple[SelectedArtifactRef, ...]


class ContextWindowCitation(_Contract):
    """A local citation mapped to the declared case fragment and requirement."""

    source_key: str
    requirement_id: str
    role: Literal["assertion", "exception", "objection"]
    citation: ContextCitation


class ContextWindowReading(_Contract):
    """One separately produced candidate and its independently reopened citations."""

    window_index: int
    explanation: str
    citations: tuple[ContextWindowCitation, ...]
    audit: ContextModelAudit
    completion: ContextCompletionReading | None = None


class ContextWindowGrant(_Contract):
    """The current selected grant revision used for the coverage check."""

    grant_id: str
    grant_event_sha256: _Digest


class ContextWindowSetProjection(_Contract):
    """Public coverage and cost for declared fragments, without policy authority."""

    status: Literal["candidate_unverified", "blocked"]
    reason: str | None = None
    coverage_scope: Literal["declared_fragments_only"] = "declared_fragments_only"
    expected_fragments: int
    covered_fragments: int
    unresolved_source_keys: tuple[str, ...] = ()
    total_windows: int
    window_start: int
    next_window: int | None = None
    windows: tuple[ContextWindowReading, ...] = ()
    maximum_reserved_usd: str | None
    verified_billed_usd: str | None = None
    authoritative_for: tuple[()] = ()


class ContextWindowSetReading(ContextWindowSetProjection):
    """Internal reading with grant revisions retained for the delivery fence."""

    grants: tuple[ContextWindowGrant, ...] = ()


def _hash(data: bytes) -> str:
    return "sha256:" + sha256(data).hexdigest()


def _source_index(source: ContextWindowSource) -> _SourceIndex:
    return _SourceIndex(
        source_key=source.source_key,
        requirement_id=source.requirement_id,
        role=source.role,
        selection_sha256=_hash(source.selection.model_dump_json().encode()),
        quote_chars=len(source.selection.span.quote),
    )


def _iter_parts(plan: _Plan) -> Iterator[tuple[int, ...]]:
    """Yield bounded source-index groups without retaining the complete partition map."""
    current: list[int] = []
    chars = 0
    for index, source in enumerate(plan.sources):
        if source.quote_chars > plan.max_context_chars:
            raise ValueError("context_windows_fragment_exceeds_window")
        if current and (
            len(current) >= plan.max_sources_per_window
            or chars + source.quote_chars > plan.max_context_chars
        ):
            yield tuple(current)
            current = []
            chars = 0
        current.append(index)
        chars += source.quote_chars
    if current:
        yield tuple(current)


def _part_count(plan: _Plan) -> int:
    """Validate and count the selected partitions without building an index."""
    return sum(1 for _ in _iter_parts(plan))


def _part_at(plan: _Plan, index: int) -> tuple[int, ...] | None:
    """Return one selected partition without materializing its siblings."""
    if index < 0:
        return None
    target = integer_index(index)
    return next(
        (part for position, part in enumerate(_iter_parts(plan)) if position == target), None
    )


def _selection(plan: _Plan, group: tuple[ContextWindowSource, ...]) -> ContextSelection:
    chosen = tuple(
        source.selection.model_copy(update={"required_for_decision": True}) for source in group
    )
    return ContextSelection(
        case_id=plan.case_id,
        case_edition=plan.case_edition,
        task_role=plan.task_role,
        audience=plan.audience,
        question=plan.question,
        max_context_chars=plan.max_context_chars,
        sources=chosen,
        response_profile=plan.response_profile,
    )


def _read_model[T: BaseModel](
    cas: FileSystemCAS, scope: AccessScope, ref: SelectedArtifactRef, kind: str, model: type[T]
) -> T:
    tenant, cell, _ = _scope_identity(scope)
    payload = _read_binding_artifact(
        store=cas.for_tenant(tenant, cell), ref=ref, kind=kind, tenant=tenant, cell=cell
    )
    return model.model_validate_json(json.dumps(payload, ensure_ascii=False))


def _plan(cas: FileSystemCAS, scope: AccessScope, ref: SelectedArtifactRef) -> _Plan:
    plan = _read_model(cas, scope, ref, _PLAN_KIND, _Plan)
    if (plan.tenant_id, plan.cell_id, plan.actor_subject) != _scope_identity(scope):
        raise ValueError("context_windows_scope_mismatch")
    return plan


def _source_group(
    plan: _Plan, sources: ContextWindowSourceAccess, part: tuple[int, ...]
) -> tuple[ContextWindowSource, ...]:
    if not callable(sources) and (type(sources) is not tuple or len(sources) != len(plan.sources)):
        raise ValueError("context_windows_sources_incomplete")
    selected = []
    for index in part:
        wanted = plan.sources[index]
        source = sources(wanted.source_key) if callable(sources) else sources[index]
        if type(source) is not ContextWindowSource or _source_index(source) != wanted:
            raise ValueError("context_windows_source_changed")
        selected.append(source)
    return tuple(selected)


def _ledger_matches(plan: _Plan, budget: GatewayRouteBudget) -> bool:
    owner, resource, _ = budget.ledger.continuation_binding()
    return (
        owner == plan.ledger_owner
        and resource == plan.ledger_resource
        and budget.budget_key == plan.budget_key
        and budget.functional_probe_key == plan.functional_probe_key
        and budget.tariff_sha256 == plan.tariff_sha256
        and (budget.tariff.provider_route, budget.tariff.model) == (plan.url, plan.model)
    )


def _policy(
    plan: _Plan, plan_ref: SelectedArtifactRef, index: int
) -> BudgetLedgerPhysicalAttemptPolicy:
    return BudgetLedgerPhysicalAttemptPolicy(
        scope_id=f"context-window:{str(plan_ref.artifact_id).removeprefix('sha256:')}:{index}",
        max_attempts=1,
        deadline_utc=plan.deadline_utc,
    )


def _operation_id(plan_ref: SelectedArtifactRef, index: int) -> str:
    return f"context-window:{str(plan_ref.artifact_id).removeprefix('sha256:')}:{index}"


def create_context_window_plan(
    *,
    cas: FileSystemCAS,
    scope: AccessScope,
    sources: Iterable[ContextWindowSource],
    case_id: str,
    case_edition: str,
    task_role: str,
    audience: str,
    question: str,
    max_context_chars: int,
    max_sources_per_window: int,
    response_profile: ContextOutputProfile | Literal["concise"] | None,
    max_completion_tokens: int,
    profile_id: str,
    model: str,
    config: GatewayLLMConfig,
    budget: GatewayRouteBudget,
    deadline_utc: datetime,
) -> SelectedArtifactRef:
    """Persist the declared coverage and resource owner without source quotations.

    Args:
        cas: Tenant-scoped artifact storage.
        scope: The actual case recipient.
        sources: Ordered, explicitly selected required fragments.
        case_id: Case identity.
        case_edition: Exact case revision.
        task_role: Purpose authorized by every source.
        audience: Audience authorized by every source.
        question: Question applied separately to every window.
        max_context_chars: Per-window context budget accepted by the existing owner.
        max_sources_per_window: Per-window citation count accepted by the existing owner.
        response_profile: Existing candidate output format.
        max_completion_tokens: Upper bound for per-window measured sizing.
        profile_id: Selected model profile.
        model: Selected model identity.
        config: Gateway route and model profile configuration.
        budget: Existing shared physical-route budget.
        deadline_utc: Latest authorized time for a physical attempt.

    Returns:
        SelectedArtifactRef: Immutable plan without copied source quotations.

    Raises:
        ValueError: If scope, window shape or route allocation is not established.
    """
    tenant, cell, actor = _scope_identity(scope)
    if (
        type(max_sources_per_window) is not int
        or max_sources_per_window < 1
        or type(max_completion_tokens) is not int
        or not 1 <= max_completion_tokens <= budget.tariff.max_completion_tokens
        or config.default_provider is None
        or config.fallback_urls
        or config.max_retries
        or budget.physical_attempt_policy is not None
        or (budget.tariff.provider_route, budget.tariff.model) != (config.base_url, model)
        or config._selected_profile(profile_id).model_id != model
        or deadline_utc.tzinfo is None
        or deadline_utc.utcoffset() is None
        or deadline_utc <= datetime.now(UTC)
    ):
        raise ValueError("context_windows_route_not_admitted")
    field_limit = next(
        item.max_length
        for item in ContextSelection.model_fields["sources"].metadata
        if getattr(item, "max_length", None) is not None
    )
    if max_sources_per_window > field_limit:
        raise ValueError("context_windows_source_count_exceeds_consumer")
    if type(response_profile) is ContextOutputProfile:
        response_profile = ContextOutputProfile.model_validate(response_profile.model_dump())
    profile, endpoint = config.profile_fingerprints(profile_id)
    owner, resource, _ = budget.ledger.continuation_binding()
    indexed: list[_SourceIndex] = []
    for source in sources:
        if type(source) is not ContextWindowSource:
            raise ValueError("context_windows_sources_invalid")
        ContextSelection(
            case_id=case_id,
            case_edition=case_edition,
            task_role=task_role,
            audience=audience,
            question=question,
            max_context_chars=max_context_chars,
            sources=(source.selection,),
            response_profile=response_profile,
        )
        indexed.append(_source_index(source))
    if not indexed:
        raise ValueError("context_windows_sources_invalid")
    plan = _Plan(
        tenant_id=tenant,
        cell_id=cell,
        actor_subject=actor,
        case_id=case_id,
        case_edition=case_edition,
        task_role=task_role,
        audience=audience,
        question=question,
        response_profile=response_profile,
        max_context_chars=max_context_chars,
        max_sources_per_window=max_sources_per_window,
        max_completion_tokens=max_completion_tokens,
        sources=tuple(indexed),
        profile_id=profile_id,
        profile_fingerprint=profile,
        endpoint_fingerprint=endpoint,
        model=model,
        provider=config.default_provider,
        url=config.base_url,
        tariff_sha256=budget.tariff_sha256,
        budget_key=budget.budget_key,
        functional_probe_key=budget.functional_probe_key,
        ledger_owner=owner,
        ledger_resource=resource,
        deadline_utc=deadline_utc,
    )
    _part_count(plan)
    return _put_binding_artifact(
        store=cas.for_tenant(tenant, cell),
        tenant=tenant,
        cell=cell,
        kind=_PLAN_KIND,
        payload=plan.model_dump(mode="json"),
    )


def _reopen_window(
    *,
    cas: FileSystemCAS,
    rights: SourceRightsJournal,
    scope: AccessScope,
    plan: _Plan,
    plan_ref: SelectedArtifactRef,
    index: int,
    selection: ContextSelection,
    receipt: _WindowReceipt | None,
    charge: BudgetLedgerComputeReservation | None,
) -> (
    tuple[str, ContextModelAudit, dict[str, ContextCitation], ContextCompletionReading | None]
    | None
):
    """Reconcile a resumed or displayed window against its actual candidate and charge."""
    if (
        receipt is None
        or receipt.candidate_ref.kind != CANDIDATE_KIND
        or receipt.selection_sha256 != _hash(selection.model_dump_json().encode())
        or receipt.binding.operation_id != _operation_id(plan_ref, index)
        or receipt.binding.spend_identity != plan.budget_key
        or receipt.binding.profile_id != plan.profile_id
        or receipt.binding.profile_fingerprint != plan.profile_fingerprint
        or receipt.binding.endpoint_fingerprint != plan.endpoint_fingerprint
    ):
        return None
    reading = read_context_candidate(
        cas=cas,
        rights=rights,
        scope=scope,
        selection=selection,
        record_ref=receipt.candidate_ref,
        expected_operation_binding=receipt.binding,
    )
    by_id = {citation.citation_id: citation for citation in reading.citations}
    if (
        reading.status != "candidate_unverified"
        or not reading.explanation
        or reading.omissions
        or len(by_id) != len(reading.citations)
        or set(by_id) != {f"span-{i + 1}" for i in range(len(selection.sources))}
        or reading.audit is None
        or reading.audit.physical_attempt_id is None
        or reading.audit.physical_payload_sha256 is None
        or charge is None
        or charge.event_id != "gateway:" + reading.audit.physical_attempt_id
        or charge.provider_dispatch is None
        or charge.provider_dispatch.operation_binding != receipt.binding
        or charge.provider_dispatch.payload_sha256
        != reading.audit.physical_payload_sha256.removeprefix("sha256:")
    ):
        return None
    return reading.explanation, reading.audit, by_id, reading.completion


async def produce_context_window(
    *,
    cas: FileSystemCAS,
    rights: SourceRightsJournal,
    scope: AccessScope,
    plan_ref: SelectedArtifactRef,
    sources: ContextWindowSourceAccess,
    window_index: int,
    config: GatewayLLMConfig,
    budget: GatewayRouteBudget,
    prior_receipt: SelectedArtifactRef | None = None,
) -> SelectedArtifactRef:
    """Produce one bounded window under the existing source and budget owners.

    A supplied matching receipt is returned without another model call. A lost
    response or receipt cannot be dispatched again under this plan: the budget
    ledger counts at most one physical attempt per selected window.
    """
    tenant, cell, _ = _scope_identity(scope)
    plan = _plan(cas, scope, plan_ref)
    if not _ledger_matches(plan, budget):
        raise ValueError("context_windows_inputs_changed")
    part = _part_at(plan, window_index)
    if part is None:
        raise ValueError("context_windows_index_invalid")
    selection = _selection(plan, _source_group(plan, sources, part))
    if prior_receipt is not None:
        old = _read_model(cas, scope, prior_receipt, _RECEIPT_KIND, _WindowReceipt)
        if old.plan_ref != plan_ref or old.window_index != window_index:
            raise ValueError("context_windows_receipt_scope_mismatch")
        charges, _, _ = _window_charges(plan, plan_ref, budget, window_count=_part_count(plan))
        if (
            _reopen_window(
                cas=cas,
                rights=rights,
                scope=scope,
                plan=plan,
                plan_ref=plan_ref,
                index=window_index,
                selection=selection,
                receipt=old,
                charge=charges.get(window_index),
            )
            is None
        ):
            raise ValueError("context_windows_receipt_unavailable")
        return prior_receipt
    if (
        config.base_url != plan.url
        or config.default_provider != plan.provider
        or config.fallback_urls
        or config.max_retries
        or config.profile_fingerprints(plan.profile_id)
        != (plan.profile_fingerprint, plan.endpoint_fingerprint)
    ):
        raise ValueError("context_windows_profile_changed")
    binding = prepare_context_operation_binding(
        cas=cas,
        rights=rights,
        scope=scope,
        selection=selection,
        config=config,
        model_name=plan.model,
        profile_id=plan.profile_id,
        operation_id=_operation_id(plan_ref, window_index),
        spend_identity=plan.budget_key,
        max_completion_tokens=plan.max_completion_tokens,
        route_budget=budget,
    )
    route = replace(
        budget,
        operation_binding=binding,
        physical_attempt_policy=_policy(plan, plan_ref, window_index),
    )
    record_ref = await produce_context_candidate(
        cas=cas,
        rights=rights,
        scope=scope,
        selection=selection,
        config=config,
        model_name=plan.model,
        operation_binding=binding,
        route_budgets={plan.url: route},
    )
    receipt = _WindowReceipt(
        plan_ref=plan_ref,
        window_index=window_index,
        selection_sha256=_hash(selection.model_dump_json().encode()),
        binding=binding,
        candidate_ref=_selected_artifact_ref(record_ref),
    )
    return _put_binding_artifact(
        store=cas.for_tenant(tenant, cell),
        tenant=tenant,
        cell=cell,
        kind=_RECEIPT_KIND,
        payload=receipt.model_dump(mode="json"),
    )


def persist_context_window_set(
    *,
    cas: FileSystemCAS,
    scope: AccessScope,
    plan_ref: SelectedArtifactRef,
    receipt_refs: tuple[SelectedArtifactRef, ...],
) -> SelectedArtifactRef:
    """Persist a possibly incomplete set, refusing duplicate or foreign windows."""
    tenant, cell, _ = _scope_identity(scope)
    plan = _plan(cas, scope, plan_ref)
    window_count = _part_count(plan)
    indexes: set[int] = set()
    for ref in receipt_refs:
        receipt = _read_model(cas, scope, ref, _RECEIPT_KIND, _WindowReceipt)
        if (
            receipt.plan_ref != plan_ref
            or receipt.window_index in indexes
            or receipt.window_index >= window_count
        ):
            raise ValueError("context_windows_receipt_scope_mismatch")
        indexes.add(receipt.window_index)
    value = _WindowSet(plan_ref=plan_ref, receipt_refs=receipt_refs)
    return _put_binding_artifact(
        store=cas.for_tenant(tenant, cell),
        tenant=tenant,
        cell=cell,
        kind=_SET_KIND,
        payload=value.model_dump(mode="json"),
    )


def context_window_set_identity(
    *, cas: FileSystemCAS, scope: AccessScope, set_ref: SelectedArtifactRef
) -> tuple[str, str]:
    """Reopen the set's exact case and edition under the actual recipient scope."""
    window_set = _read_model(cas, scope, set_ref, _SET_KIND, _WindowSet)
    plan = _plan(cas, scope, window_set.plan_ref)
    return plan.case_id, plan.case_edition


def context_window_rights_fingerprint(
    *,
    cas: FileSystemCAS,
    rights: SourceRightsJournal,
    scope: AccessScope,
    set_ref: SelectedArtifactRef,
    sources: ContextWindowSourceAccess,
) -> str:
    """Fingerprint every declared grant head, including unresolved windows.

    The digest is an internal change detector, not an access grant. Each page
    still performs the source owner's ordinary recipient and currentness checks.
    """
    window_set = _read_model(cas, scope, set_ref, _SET_KIND, _WindowSet)
    plan = _plan(cas, scope, window_set.plan_ref)
    digest = sha256(b"polisyos.context-window-rights.v1\0")

    def add(value: object) -> None:
        data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)

    for part in _iter_parts(plan):
        try:
            group = _source_group(plan, sources, part)
        except (LookupError, OSError, TypeError, ValueError):
            for index in part:
                add((plan.sources[index].source_key, "selection_unavailable"))
            continue
        for index, source in zip(part, group, strict=True):
            try:
                head = rights.current_head(source.selection.request.grant_id)
            except (SourceAccessRefusal, LookupError, OSError, ValueError):
                add((plan.sources[index].source_key, "grant_unavailable"))
            else:
                add((plan.sources[index].source_key, head.current_event_sha256, head.status))
    return digest.hexdigest()


def _window_charges(
    plan: _Plan,
    plan_ref: SelectedArtifactRef,
    budget: GatewayRouteBudget,
    *,
    window_count: int,
) -> tuple[dict[int, BudgetLedgerComputeReservation], Decimal, Decimal | None]:
    """Reconcile every physical attempt, including missing and refused outputs."""
    plan_digest = str(plan_ref.artifact_id).removeprefix("sha256:")
    operation_prefix = f"context-window:{plan_digest}:"
    charges: dict[int, BudgetLedgerComputeReservation] = {}
    reserved = Decimal(0)
    paid = Decimal(0)
    all_paid = True
    for record in budget.ledger.snapshot().compute_reservations.values():
        dispatch = record.provider_dispatch
        binding = dispatch.operation_binding if dispatch is not None else None
        operation_id = binding.operation_id if binding is not None else None
        if (
            not isinstance(operation_id, str)
            or not operation_id.startswith(operation_prefix)
            or record.key != plan.budget_key
        ):
            continue
        index_text = operation_id.removeprefix(operation_prefix)
        if not index_text or not index_text.isascii() or not index_text.isdecimal():
            continue
        try:
            index = int(index_text)
        except ValueError:
            continue
        if index >= window_count or str(index) != index_text:
            continue
        if (
            index in charges
            or dispatch is None
            or dispatch.physical_attempt_policy != _policy(plan, plan_ref, index)
        ):
            raise ValueError("context_windows_charge_scope_mismatch")
        attempt = record.event_id.removeprefix("gateway:")
        if record.event_id != "gateway:" + attempt or dispatch.payload_sha256 is None:
            raise ValueError("context_windows_charge_identity_invalid")
        route = replace(
            budget,
            operation_binding=binding,
            physical_attempt_policy=_policy(plan, plan_ref, index),
        )
        charge = route.read_admitted(attempt, dispatch.payload_sha256)
        charges[index] = charge
        reserved += charge.reserved_amount
        if charge.status == "settled" and charge.selected_receipt_ref is not None:
            try:
                signed = SignedGatewayProviderReceipt.model_validate_json(
                    route.cas.get_bytes(charge.selected_receipt_ref)
                )
                verified, actual = route._verify(signed)
                if actual != charge or charge.actual_amount != Decimal(verified.cost_usd):
                    raise ValueError("context_windows_charge_mismatch")
                paid += charge.actual_amount
            except (LookupError, OSError, TypeError, ValueError):
                all_paid = False
        else:
            all_paid = False
    return charges, reserved, paid if all_paid and len(charges) == window_count else None


def read_context_window_set(
    *,
    cas: FileSystemCAS,
    rights: SourceRightsJournal,
    scope: AccessScope,
    set_ref: SelectedArtifactRef,
    sources: ContextWindowSourceAccess,
    budget: GatewayRouteBudget,
    page: ContextWindowPage,
) -> ContextWindowSetReading:
    """Reopen every source while returning at most the requested page of windows.

    A source resolver can reopen each fragment on demand. Coverage pertains to
    the complete declared case even when only one page of text is returned.
    """
    window_set = _read_model(cas, scope, set_ref, _SET_KIND, _WindowSet)
    plan = _plan(cas, scope, window_set.plan_ref)
    expected_fragments = len(plan.sources)
    total_windows = _part_count(plan)
    if type(page) is not ContextWindowPage:
        raise ValueError("context_windows_page_invalid")
    page = ContextWindowPage.model_validate(page.model_dump(mode="python"))
    if page.start > total_windows:
        raise ValueError("context_windows_page_invalid")
    end = min(total_windows, page.start + page.limit)

    def expected_source_keys() -> tuple[str, ...]:
        return tuple(source.source_key for source in plan.sources)

    try:
        inputs_match = (
            callable(sources) or (type(sources) is tuple and len(sources) == len(plan.sources))
        ) and _ledger_matches(plan, budget)
    except (LookupError, OSError, TypeError, ValueError):
        inputs_match = False
    if not inputs_match:
        return ContextWindowSetReading(
            status="blocked",
            reason="context_windows_inputs_changed",
            expected_fragments=expected_fragments,
            covered_fragments=0,
            unresolved_source_keys=expected_source_keys(),
            total_windows=total_windows,
            window_start=page.start,
            maximum_reserved_usd=None,
        )
    try:
        charges, reserved, paid = _window_charges(
            plan, window_set.plan_ref, budget, window_count=total_windows
        )
    except (LLMSettlementOwnershipError, LookupError, OSError, TypeError, ValueError):
        return ContextWindowSetReading(
            status="blocked",
            reason="context_windows_charge_scope_mismatch",
            expected_fragments=expected_fragments,
            covered_fragments=0,
            unresolved_source_keys=expected_source_keys(),
            total_windows=total_windows,
            window_start=page.start,
            maximum_reserved_usd=None,
        )
    receipt_refs: dict[int, SelectedArtifactRef] = {}
    for ref in window_set.receipt_refs:
        try:
            receipt = _read_model(cas, scope, ref, _RECEIPT_KIND, _WindowReceipt)
        except (LookupError, OSError, TypeError, ValueError):
            return ContextWindowSetReading(
                status="blocked",
                reason="context_windows_receipt_unavailable",
                expected_fragments=expected_fragments,
                covered_fragments=0,
                unresolved_source_keys=expected_source_keys(),
                total_windows=total_windows,
                window_start=page.start,
                maximum_reserved_usd=str(reserved),
            )
        if (
            receipt.plan_ref != window_set.plan_ref
            or receipt.window_index in receipt_refs
            or receipt.window_index >= total_windows
        ):
            return ContextWindowSetReading(
                status="blocked",
                reason="context_windows_receipt_scope_mismatch",
                expected_fragments=expected_fragments,
                covered_fragments=0,
                unresolved_source_keys=expected_source_keys(),
                total_windows=total_windows,
                window_start=page.start,
                maximum_reserved_usd=str(reserved),
            )
        receipt_refs[receipt.window_index] = ref
    readings: list[ContextWindowReading] = []
    unresolved_indexes: set[int] = set()
    heads: dict[str, str] = {}
    for index, part in enumerate(_iter_parts(plan)):
        receipt_ref = receipt_refs.get(index)
        receipt: _WindowReceipt | None = None
        if receipt_ref is not None:
            try:
                receipt = _read_model(cas, scope, receipt_ref, _RECEIPT_KIND, _WindowReceipt)
            except (LookupError, OSError, TypeError, ValueError):
                return ContextWindowSetReading(
                    status="blocked",
                    reason="context_windows_receipt_unavailable",
                    expected_fragments=expected_fragments,
                    covered_fragments=0,
                    unresolved_source_keys=expected_source_keys(),
                    total_windows=total_windows,
                    window_start=page.start,
                    maximum_reserved_usd=str(reserved),
                )
            if receipt.plan_ref != window_set.plan_ref or receipt.window_index != index:
                return ContextWindowSetReading(
                    status="blocked",
                    reason="context_windows_receipt_scope_mismatch",
                    expected_fragments=expected_fragments,
                    covered_fragments=0,
                    unresolved_source_keys=expected_source_keys(),
                    total_windows=total_windows,
                    window_start=page.start,
                    maximum_reserved_usd=str(reserved),
                )
        try:
            group = _source_group(plan, sources, part)
            selection = _selection(plan, group)
        except (LookupError, OSError, TypeError, ValueError):
            unresolved_indexes.update(part)
            continue
        reopened = _reopen_window(
            cas=cas,
            rights=rights,
            scope=scope,
            plan=plan,
            plan_ref=window_set.plan_ref,
            index=index,
            selection=selection,
            receipt=receipt,
            charge=charges.get(index),
        )
        if reopened is None:
            unresolved_indexes.update(part)
            continue
        explanation, audit, by_id, completion = reopened
        include_window = page.start <= index < end
        citations: list[ContextWindowCitation] | None = [] if include_window else None
        for ordinal, source_index in enumerate(part, 1):
            selected = plan.sources[source_index]
            citation = by_id[f"span-{ordinal}"]
            grant = group[ordinal - 1].selection.request.grant_id
            prior = heads.setdefault(grant, citation.grant_event_sha256)
            if prior != citation.grant_event_sha256:
                unresolved_indexes.add(source_index)
            if citations is not None:
                citations.append(
                    ContextWindowCitation(
                        source_key=selected.source_key,
                        requirement_id=selected.requirement_id,
                        role=selected.role,
                        citation=citation,
                    )
                )
        if citations is not None:
            readings.append(
                ContextWindowReading(
                    window_index=index,
                    explanation=explanation,
                    citations=tuple(citations),
                    audit=audit,
                    completion=completion,
                )
            )
    if not unresolved_indexes:
        try:
            with rights.hold_source_currentness(
                tuple(heads),
                scope=scope,
                required_effects=("read", "derive", "release"),
                purpose=plan.task_role,
                audience=plan.audience,
            ):
                if any(
                    rights.current_head(grant).grant_event_sha256 != event
                    for grant, event in heads.items()
                ):
                    raise ValueError("context_windows_source_changed_during_read")
        except (SourceAccessRefusal, LookupError, OSError, ValueError):
            unresolved_indexes.update(range(expected_fragments))
    if unresolved_indexes:
        return ContextWindowSetReading(
            status="blocked",
            reason="context_windows_incomplete_or_stale",
            expected_fragments=expected_fragments,
            covered_fragments=expected_fragments - len(unresolved_indexes),
            unresolved_source_keys=tuple(
                source.source_key
                for index, source in enumerate(plan.sources)
                if index in unresolved_indexes
            ),
            total_windows=total_windows,
            window_start=page.start,
            grants=tuple(
                ContextWindowGrant(grant_id=grant, grant_event_sha256=event)
                for grant, event in heads.items()
            ),
            maximum_reserved_usd=str(reserved),
        )
    return ContextWindowSetReading(
        status="candidate_unverified",
        expected_fragments=expected_fragments,
        covered_fragments=expected_fragments,
        total_windows=total_windows,
        window_start=page.start,
        next_window=end if end < total_windows else None,
        windows=tuple(readings),
        grants=tuple(
            ContextWindowGrant(grant_id=grant, grant_event_sha256=event)
            for grant, event in heads.items()
        ),
        maximum_reserved_usd=str(reserved),
        verified_billed_usd=str(paid) if paid is not None else None,
    )


@contextmanager
def hold_context_window_delivery(
    *,
    cas: FileSystemCAS,
    rights: SourceRightsJournal,
    scope: AccessScope,
    set_ref: SelectedArtifactRef,
    sources: ContextWindowSourceAccess,
    budget: GatewayRouteBudget,
    page: ContextWindowPage,
) -> Iterator[tuple[ContextWindowSetReading, Callable[[], None]]]:
    """Hold every selected grant through delivery of one complete window set."""
    reading = read_context_window_set(
        cas=cas,
        rights=rights,
        scope=scope,
        set_ref=set_ref,
        sources=sources,
        budget=budget,
        page=page,
    )
    if reading.status != "candidate_unverified":
        raise SourceDeliveryRefusedError("context_windows_delivery_incomplete")
    window_set = _read_model(cas, scope, set_ref, _SET_KIND, _WindowSet)
    plan = _plan(cas, scope, window_set.plan_ref)
    heads = {grant.grant_id: grant.grant_event_sha256 for grant in reading.grants}
    try:
        deadline = min(rights.current_head(grant).grant.expires_at for grant in heads)
        with rights.hold_source_currentness(
            tuple(heads),
            scope=scope,
            required_effects=("read", "derive", "release"),
            purpose=plan.task_role,
            audience=plan.audience,
        ):
            if any(
                rights.current_head(grant).grant_event_sha256 != event
                for grant, event in heads.items()
            ):
                raise ValueError("context_windows_source_changed_during_delivery")
            fence = SourceDeliveryFence(deadline)
            fence.require_current_time()
            yield reading, fence.require_current_time
    except (SourceAccessRefusal, LookupError, OSError, ValueError) as exc:
        raise SourceDeliveryRefusedError("context_windows_source_release_refused") from exc
