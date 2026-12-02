"""CAS-backed lesson registry for funnel failures and transfer-aware reuse."""

from __future__ import annotations

import fcntl
import math
import os
import re
import stat
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4
from weakref import WeakKeyDictionary

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from polisyos.common import timestamps
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    InputRef,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.ir import FailureSeverity, TypedFailureCard
from polisyos.scientist.methods.autotune.models import default_search_registry_root
from polisyos.scientist.methods.search.objective import ObjectiveScoreStatus
from polisyos.scientist.methods.search.transfer_context import (
    TransferAuditHop,
    TransferContext,
    TransferPathBinding,
    TransferPolicy,
    TransferScopeRefusal,
    TransferScopeRefusalReason,
    TransferScopeRefusedError,
    TransferSourceScope,
    TransferTenantScopeStatus,
    _retained_transfer_provenance_weight,
    anonymize_tenant_id,
    build_transfer_hop,
    compute_provenance_weight,
    decode_transfer_scope_path,
    make_transfer_scope_refusal,
    resolve_transfer_context,
    transfer_scope_path_parts,
    transfer_scope_refusal,
)

if TYPE_CHECKING:
    from polisyos.core.run import RunContext

_LESSON_CARD_KIND = "scientist.search.lesson_card"
_LESSON_INDEX_KIND = "scientist.search.lesson_index"
_LESSON_TRANSFER_SOURCE_ROLE = "lesson_transfer_source"
_PREDICTIVE_LESSON_TYPE = "selected_predictive_reassessment"
_SELECTED_ASSESSMENT = "selected_lesson_assessment"
_PREVIOUS_ASSESSMENT = "prior_lesson_assessment"
_LESSON_CARD_SCHEMA = SchemaInfo(name="polisyos.scientist.search.LessonCard", version="2.0")
_LESSON_INDEX_SCHEMA = SchemaInfo(
    name="polisyos.scientist.search.LessonIndexSnapshot",
    version="3.0",
)
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(slots=True)
class _LessonIndexLockState:
    """Track one process-owned descriptor for a reentrant index lock."""

    descriptor: int
    owner_pid: int
    depth: int = 0


_INDEX_WRITE_LOCK_COUNT = 64
_INDEX_WRITE_THREAD_LOCKS = tuple(threading.RLock() for _ in range(_INDEX_WRITE_LOCK_COUNT))
_INDEX_WRITE_ACTIVE = threading.local()
_INDEX_WRITE_LOCK_REGISTRY: dict[int, _LessonIndexLockState] = {}
_INDEX_WRITE_LOCK_REGISTRY_GUARD = threading.Lock()


def _before_lesson_index_lock_fork() -> None:
    """Keep descriptor registration stable while the process forks."""
    _INDEX_WRITE_LOCK_REGISTRY_GUARD.acquire()


def _after_lesson_index_lock_fork_parent() -> None:
    """Resume descriptor registration in the parent after fork."""
    _INDEX_WRITE_LOCK_REGISTRY_GUARD.release()


def _after_lesson_index_lock_fork_child() -> None:
    """Close inherited descriptor copies and reset child-only lock state."""
    global _INDEX_WRITE_LOCK_REGISTRY
    global _INDEX_WRITE_LOCK_REGISTRY_GUARD
    global _INDEX_WRITE_THREAD_LOCKS
    global _INDEX_WRITE_ACTIVE

    for state in _INDEX_WRITE_LOCK_REGISTRY.values():
        try:
            os.close(state.descriptor)
        except OSError:
            pass
    _INDEX_WRITE_LOCK_REGISTRY = {}
    _INDEX_WRITE_LOCK_REGISTRY_GUARD = threading.Lock()
    _INDEX_WRITE_THREAD_LOCKS = tuple(threading.RLock() for _ in range(_INDEX_WRITE_LOCK_COUNT))
    _INDEX_WRITE_ACTIVE = threading.local()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_before_lesson_index_lock_fork,
        after_in_parent=_after_lesson_index_lock_fork_parent,
        after_in_child=_after_lesson_index_lock_fork_child,
    )


@contextmanager
def _lesson_index_write_lock(index_path: Path) -> Iterator[None]:
    """Serialize one local lesson-index read/modify/write across threads and processes.

    The permanent lock file lives next to the selected index. This contract is
    limited to local filesystems that honor POSIX ``flock``; it does not claim
    coordination for remote object stores or filesystems without shared locks.
    """
    output_parent = index_path.parent.resolve()
    lock_path = output_parent / ".index-write.lock"
    lock_key = os.fspath(lock_path)
    stripe = int.from_bytes(sha256(os.fsencode(lock_key)).digest()[:4], "big")
    thread_lock = _INDEX_WRITE_THREAD_LOCKS[stripe % _INDEX_WRITE_LOCK_COUNT]

    with thread_lock:
        active = getattr(_INDEX_WRITE_ACTIVE, "active", None)
        if active is None:
            active = {}
            _INDEX_WRITE_ACTIVE.active = active
        state = active.get(lock_key)
        if state is None:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            with _INDEX_WRITE_LOCK_REGISTRY_GUARD:
                descriptor = os.open(lock_path, flags, 0o600)
                try:
                    is_regular_file = stat.S_ISREG(os.fstat(descriptor).st_mode)
                except BaseException:
                    os.close(descriptor)
                    raise
                if not is_regular_file:
                    os.close(descriptor)
                    raise OSError("lesson_index_write_lock_not_regular")
                state = _LessonIndexLockState(descriptor=descriptor, owner_pid=os.getpid())
                _INDEX_WRITE_LOCK_REGISTRY[id(state)] = state
            active[lock_key] = state
            try:
                fcntl.flock(state.descriptor, fcntl.LOCK_EX)
            except BaseException:
                try:
                    with _INDEX_WRITE_LOCK_REGISTRY_GUARD:
                        try:
                            os.close(state.descriptor)
                        finally:
                            _INDEX_WRITE_LOCK_REGISTRY.pop(id(state), None)
                finally:
                    active.pop(lock_key, None)
                raise
        state.depth += 1
        try:
            yield
        finally:
            if state.owner_pid == os.getpid():
                state.depth -= 1
                if state.depth == 0:
                    try:
                        with _INDEX_WRITE_LOCK_REGISTRY_GUARD:
                            try:
                                fcntl.flock(state.descriptor, fcntl.LOCK_UN)
                            finally:
                                os.close(state.descriptor)
                                _INDEX_WRITE_LOCK_REGISTRY.pop(id(state), None)
                    finally:
                        if active.get(lock_key) is state:
                            del active[lock_key]


class LessonKind(str, Enum):
    """Lesson kind public type."""

    FAILURE = "failure"
    SUCCESS = "success"
    OPPORTUNITY = "opportunity"


class LessonTrustLevel(str, Enum):
    """Lesson trust level public type."""

    LOCAL = "local"
    TRANSFERRED = "transferred"
    LOW_CONFIDENCE = "low_confidence"


class LessonCard(BaseModel):
    """Immutable lesson card stored in CAS."""

    model_config = ConfigDict(extra="forbid")

    lesson_id: str = Field(default_factory=lambda: uuid4().hex)
    schema_version: Literal["1.0", "2.0"] = "2.0"
    kind: LessonKind
    summary: str = Field(min_length=1)
    failure_type: str = Field(min_length=1)
    stage_name: str = Field(min_length=1)
    fidelity_level: int = Field(ge=0)
    candidate_hash: str = Field(min_length=1)
    source_run_id: str = Field(min_length=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    trust_level: LessonTrustLevel = LessonTrustLevel.LOCAL
    task_family: str = Field(default="policy", min_length=1)
    domain: str = Field(default="general", min_length=1)
    provenance_weight: float = Field(default=1.0, ge=0.0, le=1.0)
    last_accessed_at: datetime | None = None
    transfer_chain: list[TransferAuditHop] = Field(default_factory=list)
    origin_run_id: str | None = None
    origin_domain: str | None = None
    origin_tenant_hash: str | None = None
    origin_tenant_scope_status: TransferTenantScopeStatus = TransferTenantScopeStatus.UNKNOWN
    tags: list[str] = Field(default_factory=list)
    remediation_hint: str | None = None
    mutation_hints: list[str] = Field(default_factory=list)
    anti_patterns: list[str] = Field(default_factory=list)
    failure_card_refs: list[ArtifactRef] = Field(default_factory=list)
    trace_refs: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _PredictiveLessonBasis:
    report_id: str
    observed_at: datetime
    candidate_id: str
    candidate_profile: str
    selected_subject: tuple[tuple[str, str, str], ...]
    method: tuple[str, str, str, float]
    observed_data_id: str
    observed_rows: tuple[tuple[str, float], ...]
    interval_hits: int


class LessonQuery(BaseModel):
    """Query filters for lesson retrieval."""

    model_config = ConfigDict(extra="forbid")

    failure_type: str | None = None
    stage_name: str | None = None
    fidelity_level: int | None = Field(default=None, ge=0)
    tags: list[str] = Field(default_factory=list)
    candidate_hash: str | None = None
    source_run_id: str | None = None
    task_family: str | None = None
    domain: str | None = None
    tenant_hash: str | None = None
    trust_levels: list[LessonTrustLevel] = Field(default_factory=list)
    min_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    min_tag_overlap: int = Field(default=1, ge=0, le=50)
    limit: int = Field(default=10, ge=1, le=100)
    as_of: datetime | None = None

    @field_validator("as_of")
    @classmethod
    def _validate_as_of(cls, value: datetime | None) -> datetime | None:
        return timestamps.ensure_utc(value) if value is not None else None

    @classmethod
    def for_search_context(cls, context: Mapping[str, Any]) -> tuple[LessonQuery, TransferContext]:
        """Resolve generator selector defaults, scope and a single evidence cutoff.

        Args:
            context: Search inputs with an optional typed or mapping lesson query.

        Returns:
            The validated source selector and separately resolved destination.
        """
        declaration = context.get("lesson_query")
        if isinstance(declaration, cls):
            declaration = declaration.model_dump(mode="python", exclude_unset=True)
        if declaration is not None and not isinstance(declaration, Mapping):
            raise TypeError("Search lesson_query requires a typed query or mapping")
        query = cls.model_validate({"min_confidence": 0.5, "limit": 3, **(declaration or {})})
        target = resolve_transfer_context(context=context, timestamp=query.as_of)
        if "task_family" not in query.model_fields_set:
            query = query.model_copy(update={"task_family": target.task_family})
        return query, target


class LessonIndexEntry(BaseModel):
    """Mutable registry index entry for deduped lessons."""

    model_config = ConfigDict(extra="forbid")

    lesson_id: str
    artifact_ref: ArtifactRef
    normalized_signature: str
    occurrence_count: int = Field(default=1, ge=1)
    first_seen: datetime
    last_seen: datetime
    last_accessed_at: datetime | None = None
    invalidated: bool = False
    invalidation_reason: str | None = None
    tags: list[str] = Field(default_factory=list)
    card_refs: list[ArtifactRef] = Field(default_factory=list)
    kind: LessonKind
    summary: str
    failure_type: str
    stage_name: str
    fidelity_level: int = Field(ge=0)
    candidate_hash: str
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    trust_level: LessonTrustLevel = LessonTrustLevel.LOCAL
    task_family: str = Field(default="policy", min_length=1)
    domain: str = Field(default="general", min_length=1)
    provenance_weight: float = Field(default=1.0, ge=0.0, le=1.0)
    transfer_chain: list[TransferAuditHop] = Field(default_factory=list)
    origin_run_id: str | None = None
    origin_domain: str | None = None
    origin_tenant_hash: str | None = None
    origin_tenant_scope_status: TransferTenantScopeStatus = TransferTenantScopeStatus.UNKNOWN
    remediation_hint: str | None = None


class LessonIndexSnapshot(BaseModel):
    """Serializable snapshot of the lesson registry index."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0", "3.0"] = "3.0"
    snapshot_created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    task_family: str = Field(default="policy", min_length=1)
    domain: str = Field(default="general", min_length=1)
    source_scope: TransferSourceScope | None = None
    entries: list[LessonIndexEntry] = Field(default_factory=list)


class LessonTransferBundle(BaseModel):
    """Transfer candidates paired with source-scope refusals from the same scan."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidates: list[LessonCard] = Field(default_factory=list)
    scope_refusals: list[TransferScopeRefusal] = Field(default_factory=list)
    target_tenant_scope_status: TransferTenantScopeStatus = TransferTenantScopeStatus.UNKNOWN


class LessonPattern(BaseModel):
    """Compact lesson pattern whose grade names its evidence time basis."""

    model_config = ConfigDict(extra="forbid")

    lesson_id: str
    artifact_ref: ArtifactRef
    occurrence_count: int = Field(ge=1)
    kind: LessonKind
    summary: str
    failure_type: str
    stage_name: str
    fidelity_level: int = Field(ge=0)
    confidence: float = Field(ge=0.0, le=1.0)
    trust_level: LessonTrustLevel
    grade_basis: Literal["historical", "current_effective"] = "historical"
    historical_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    historical_trust_level: LessonTrustLevel | None = None
    effective_as_of: datetime | None = None
    evidence_anchor: datetime | None = None
    task_family: str = Field(default="policy", min_length=1)
    domain: str = Field(default="general", min_length=1)
    origin_tenant_scope_status: TransferTenantScopeStatus = TransferTenantScopeStatus.UNKNOWN
    provenance_weight: float = Field(default=1.0, ge=0.0, le=1.0)
    tags: list[str] = Field(default_factory=list)
    remediation_hint: str | None = None
    last_seen: datetime
    last_accessed_at: datetime | None = None

    @field_validator("effective_as_of", "evidence_anchor")
    @classmethod
    def _validate_effective_time(cls, value: datetime | None) -> datetime | None:
        return timestamps.ensure_utc(value) if value is not None else None

    @model_validator(mode="after")
    def _validate_grade_basis(self) -> LessonPattern:
        if self.grade_basis == "current_effective":
            if (
                self.historical_confidence is None
                or self.historical_trust_level is None
                or self.effective_as_of is None
                or self.evidence_anchor is None
                or self.evidence_anchor > self.effective_as_of
            ):
                raise ValueError(
                    "effective lesson grade requires a historical grade and evidence time"
                )
        elif self.effective_as_of is not None or self.evidence_anchor is not None:
            raise ValueError("historical lesson grade has no effective assessment")
        return self


def _pattern_from_entry(
    entry: LessonIndexEntry,
    *,
    historical: LessonCard | LessonIndexEntry,
    effective: LessonCard | None = None,
    as_of: datetime | None = None,
    evidence_anchor: datetime | None = None,
) -> LessonPattern:
    grade = effective if effective is not None else historical
    return LessonPattern(
        lesson_id=entry.lesson_id,
        artifact_ref=entry.artifact_ref,
        occurrence_count=entry.occurrence_count,
        kind=entry.kind,
        summary=entry.summary,
        failure_type=entry.failure_type,
        stage_name=entry.stage_name,
        fidelity_level=entry.fidelity_level,
        confidence=grade.confidence,
        trust_level=grade.trust_level,
        grade_basis="current_effective" if effective is not None else "historical",
        historical_confidence=historical.confidence,
        historical_trust_level=historical.trust_level,
        effective_as_of=as_of,
        evidence_anchor=evidence_anchor,
        task_family=entry.task_family,
        domain=entry.domain,
        origin_tenant_scope_status=entry.origin_tenant_scope_status,
        provenance_weight=grade.provenance_weight,
        tags=list(entry.tags),
        remediation_hint=entry.remediation_hint,
        last_seen=entry.last_seen,
        last_accessed_at=entry.last_accessed_at,
    )


def _normalize_text(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", value.strip().lower())[:500]


def _normalized_signature(card: LessonCard) -> str:
    tags = sorted({tag.strip().lower() for tag in card.tags if tag.strip()})
    material = "|".join(
        [
            card.kind.value,
            card.failure_type.strip().lower(),
            card.stage_name.strip().lower(),
            card.task_family.strip().lower(),
            card.domain.strip().lower(),
            _normalize_text(card.summary),
            _normalize_text(card.remediation_hint or ""),
            ",".join(tags),
        ]
    )
    return material[:1024]


def _search_source_refusal(ref: ArtifactRef | str) -> TransferScopeRefusedError:
    """Build a typed refusal for a source artifact that fails schema admission."""
    return TransferScopeRefusedError(
        [
            make_transfer_scope_refusal(
                Path(str(ref)), TransferScopeRefusalReason.INVALID_SOURCE_BODY
            )
        ]
    )


def _load_profiled_search_artifact(
    store: FileSystemCAS,
    ref: ArtifactRef | str,
    *,
    kind: str,
    schema_name: str,
    supported_versions: frozenset[str],
    model_type: type[BaseModel],
) -> BaseModel:
    """Load one exact selected manifest and require its schema to match the body."""
    from polisyos.core.artifacts import (
        artifact_ref_for_manifest,
        load_core_json_artifact,
        read_core_manifest_profile,
    )

    try:
        manifest, _ = read_core_manifest_profile(store, ref)
        declared_schema = manifest.artifact_schema
        if (
            manifest.kind != kind
            or manifest.media_type != "application/json"
            or declared_schema is None
            or declared_schema.name != schema_name
            or declared_schema.version not in supported_versions
        ):
            raise ValueError("search_artifact_manifest_schema_mismatch")
        selected_ref = artifact_ref_for_manifest(manifest)
        model = model_type.model_validate(load_core_json_artifact(store, selected_ref))
        if getattr(model, "schema_version", None) != declared_schema.version:
            raise ValueError("search_artifact_payload_schema_mismatch")
    except (FileNotFoundError, ValidationError, TypeError, ValueError):
        raise _search_source_refusal(ref) from None
    return model


def persist_lesson_card(
    store: FileSystemCAS,
    card: LessonCard,
    *,
    inputs: list[InputRef] | None = None,
    return_selected_profile: bool = False,
) -> ArtifactRef:
    """Persist one reusable lesson card.

    Args:
        store: CAS receiving the selected lesson bytes.
        card: Lesson to persist.
        inputs: Optional exact lineage inputs for the lesson.
        return_selected_profile: Return the manifest profile selected by this write.

    Returns:
        ArtifactRef: Reference to the persisted lesson and optionally its selected profile.
    """
    ref = _write_lesson_card(
        store,
        _prepare_lesson_card_for_write(card),
        inputs=inputs,
        return_selected_profile=return_selected_profile,
    )
    if return_selected_profile and ref.manifest_profile_sha256 is None:
        raise ValueError("lesson_card_selected_profile_missing")
    return ref


def _prepare_lesson_card_for_write(card: LessonCard) -> LessonCard:
    """Require known evidence and usage instants for new writes."""
    card_data = card.model_dump(mode="python")
    card_data["schema_version"] = "2.0"
    current_card = LessonCard.model_validate(card_data)
    current_card.created_at = timestamps.ensure_utc(current_card.created_at)
    if current_card.last_accessed_at is not None:
        current_card.last_accessed_at = timestamps.ensure_utc(current_card.last_accessed_at)
    return current_card


def _write_lesson_card(
    store: FileSystemCAS,
    current_card: LessonCard,
    *,
    inputs: list[InputRef] | None = None,
    return_selected_profile: bool = False,
) -> ArtifactRef:
    return store.put_json(
        current_card,
        PutOptions(
            kind=_LESSON_CARD_KIND,
            media_type="application/json",
            schema=_LESSON_CARD_SCHEMA,
            inputs=list(inputs or []),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=return_selected_profile,
    )


def load_lesson_card(store: FileSystemCAS, ref: ArtifactRef | str) -> LessonCard:
    """Load a lesson card only when its exact manifest and body schemas agree."""
    return cast(
        "LessonCard",
        _load_profiled_search_artifact(
            store,
            ref,
            kind=_LESSON_CARD_KIND,
            schema_name=_LESSON_CARD_SCHEMA.name,
            supported_versions=frozenset({"1.0", "2.0"}),
            model_type=LessonCard,
        ),
    )


def lesson_from_failure_card(
    failure_card: TypedFailureCard,
    *,
    candidate_hash: str,
    stage_name: str,
    fidelity_level: int,
    source_run_id: str,
    tags: Iterable[str] | None = None,
    trace_refs: Iterable[str] | None = None,
    transfer_context: TransferContext | None = None,
) -> LessonCard:
    """Translate a typed failure card into a reusable lesson card."""

    severity = (
        failure_card.severity.value
        if isinstance(failure_card.severity, FailureSeverity)
        else str(failure_card.severity)
    )
    metadata = {"judge_name": failure_card.judge_name, "severity": severity}
    metadata.update(failure_card.metadata)
    anti_patterns = [failure_card.failure_type]
    context = resolve_transfer_context(
        transfer_context=transfer_context, fallback_run_id=source_run_id
    )
    return LessonCard(
        kind=LessonKind.FAILURE,
        summary=failure_card.description,
        failure_type=failure_card.failure_type,
        stage_name=stage_name,
        fidelity_level=fidelity_level,
        candidate_hash=candidate_hash,
        source_run_id=source_run_id,
        confidence=1.0 if severity == FailureSeverity.BLOCKER.value else 0.75,
        trust_level=LessonTrustLevel.LOCAL,
        task_family=context.task_family,
        domain=context.domain,
        provenance_weight=1.0,
        origin_run_id=source_run_id,
        origin_domain=context.domain,
        origin_tenant_hash=context.tenant_hash,
        tags=list(tags or []),
        remediation_hint=failure_card.remediation_hint,
        anti_patterns=anti_patterns,
        failure_card_refs=(
            [ArtifactRef.model_validate(failure_card.evidence_ref.model_dump(mode="json"))]
            if failure_card.evidence_ref is not None
            else []
        ),
        trace_refs=list(trace_refs or []),
        metadata=metadata,
    )


def success_lesson_from_outcome(
    outcome: Any,
    *,
    source_run_id: str,
    tags: Iterable[str] | None = None,
    trace_refs: Iterable[str] | None = None,
    transfer_context: TransferContext | None = None,
) -> LessonCard:
    """Build a reusable success-pattern lesson from a funnel outcome."""

    final_result = getattr(outcome, "final_result", None)
    stage_name = getattr(final_result, "stage_name", "funnel")
    fidelity_level = int(getattr(final_result, "fidelity_level", 0) or 0)
    raw_value = getattr(final_result, "objective_value", None)
    score_status = getattr(final_result, "score_status", ObjectiveScoreStatus.NOT_ESTABLISHED)
    assessment = getattr(final_result, "score_assessment", None)
    assessed_value = getattr(assessment, "value", None)
    objective_value: float | None = None
    if (
        score_status is ObjectiveScoreStatus.AVAILABLE
        and getattr(assessment, "status", None) is ObjectiveScoreStatus.AVAILABLE
        and not isinstance(raw_value, bool)
        and isinstance(raw_value, (int, float))
        and math.isfinite(float(raw_value))
        and assessed_value is not None
        and float(raw_value) == float(assessed_value)
    ):
        objective_value = float(raw_value)
    final_action = str(getattr(outcome, "final_action", "complete"))
    candidate_hash = str(getattr(outcome, "candidate_hash", "unknown"))
    context = resolve_transfer_context(
        transfer_context=transfer_context, fallback_run_id=source_run_id
    )
    summary = f"Candidate reached {stage_name} with final action '{final_action}'."
    if objective_value is not None:
        summary = f"{summary[:-1]} and objective {objective_value:.4f}."
    return LessonCard(
        kind=LessonKind.SUCCESS,
        summary=summary,
        failure_type="success_pattern",
        stage_name=stage_name,
        fidelity_level=fidelity_level,
        candidate_hash=candidate_hash,
        source_run_id=source_run_id,
        confidence=0.8,
        trust_level=LessonTrustLevel.LOCAL,
        task_family=context.task_family,
        domain=context.domain,
        provenance_weight=1.0,
        origin_run_id=source_run_id,
        origin_domain=context.domain,
        origin_tenant_hash=context.tenant_hash,
        tags=list(tags or []),
        mutation_hints=["Preserve the intervention structure and causal assumptions."],
        trace_refs=list(trace_refs or []),
        metadata={
            "final_action": final_action,
            "objective_score_status": (
                score_status.value
                if isinstance(score_status, ObjectiveScoreStatus)
                else ObjectiveScoreStatus.NOT_ESTABLISHED.value
            ),
        },
    )


def _legacy_tenant_partition(tenant_hash: str | None) -> str:
    """Reproduce the pre-v2 locator only to detect, never to trust, old data."""
    normalized = (tenant_hash or "global").strip().lower() or "unknown"
    return re.sub(r"[^a-z0-9_.-]+", "_", normalized)


def _scope_refusal(path: Path, reason: TransferScopeRefusalReason) -> TransferScopeRefusal:
    return make_transfer_scope_refusal(path, reason)


class _AdvisoryLessonRead:
    """Opaque read attachment issued by one exact registry."""

    __slots__ = ("__weakref__",)

    def __init__(self) -> None:
        raise TypeError("advisory lesson readers are issued by the selected registry")


@dataclass(frozen=True, slots=True)
class _AdvisoryLessonReadBinding:
    run: RunContext
    root: Path
    scope: TransferContext
    require_current: Callable[[], None]


class LessonRegistry:
    """CAS-backed lesson registry with atomic namespaced indexes."""

    def __init__(
        self,
        root: Path | None = None,
        *,
        store: FileSystemCAS,
        transfer_policy: TransferPolicy | None = None,
    ) -> None:
        base_root = (root or (default_search_registry_root() / "lessons")).resolve()
        self._root = base_root
        self._store = store
        self._transfer_policy = transfer_policy or TransferPolicy()
        self._root.mkdir(parents=True, exist_ok=True)
        self._last_snapshot_ref: ArtifactRef | None = None
        self._advisory_readers: WeakKeyDictionary[
            _AdvisoryLessonRead, _AdvisoryLessonReadBinding
        ] = WeakKeyDictionary()
        self._advisory_readers_lock = threading.Lock()

    @property
    def root(self) -> Path:
        """Return the canonical filesystem root owned by this registry."""
        return self._root

    def record(self, card: LessonCard) -> ArtifactRef:
        return self.record_local(card)

    def record_local(
        self,
        card: LessonCard,
        *,
        context: TransferContext | None = None,
        inputs: list[InputRef] | None = None,
    ) -> ArtifactRef:
        """Persist one local lesson with its exact source lineage when supplied.

        Args:
            card: Lesson to persist.
            context: Authenticated destination scope for the lesson.
            inputs: Selected artifact inputs to attach to the stored lesson.

        Returns:
            The exact selected artifact reference written to the registry.
        """
        if card.failure_type == _PREDICTIVE_LESSON_TYPE:
            raise ValueError("predictive assessment requires selected evidence")
        return self._record_local(card, context=context, inputs=inputs)

    def preflight_local_once(
        self,
        card: LessonCard,
        *,
        context: TransferContext | None = None,
        inputs: list[InputRef] | None = None,
    ) -> ArtifactRef:
        """Persist the exact normalized card required before one-time admission.

        Args:
            card: Lesson whose selected CAS view will be admitted once.
            context: Authenticated destination scope for the lesson.
            inputs: Selected artifact inputs to bind to the card manifest.

        Returns:
            The profiled card reference produced by this registry's CAS.

        Raises:
            ValueError: If the card cannot be admitted or selected profiling fails.
        """
        if card.failure_type == _PREDICTIVE_LESSON_TYPE:
            raise ValueError("predictive assessment requires selected evidence")
        target = self._resolve_local_target(card, context)
        normalized_card = self._normalized_card_for_write(card, target)
        return persist_lesson_card(
            self._store,
            normalized_card,
            inputs=inputs,
            return_selected_profile=True,
        )

    def record_local_once(
        self,
        card: LessonCard,
        *,
        context: TransferContext | None = None,
        inputs: list[InputRef] | None = None,
        required_insert_ref: ArtifactRef | None = None,
    ) -> tuple[ArtifactRef, bool]:
        """Persist one lesson by exact ID without merging retries into history.

        Args:
            card: Lesson whose ID identifies this one-time admission.
            context: Authenticated destination scope for the lesson.
            inputs: Selected artifact inputs for a newly admitted lesson.
            required_insert_ref: Exact profiled CAS card ref required for a new ID.
                When another writer already admitted this ID, the existing ref wins.

        Returns:
            The selected artifact reference and whether this call created it.

        Raises:
            ValueError: If the ID is invalidated, conflicts with indexed content, or its
                required insertion ref is not selected and verified by this registry store.
        """
        if card.failure_type == _PREDICTIVE_LESSON_TYPE:
            raise ValueError("predictive assessment requires selected evidence")
        target = self._resolve_local_target(card, context)
        index_path = self._index_path_for_context(target)
        with _lesson_index_write_lock(index_path):
            normalized_card = self._normalized_card_for_write(card, target)
            signature = _normalized_signature(normalized_card)
            snapshot = self.index_snapshot(context=target)
            id_matches = [
                entry for entry in snapshot.entries if entry.lesson_id == normalized_card.lesson_id
            ]
            if len(id_matches) > 1:
                raise ValueError("lesson_record_once_duplicate_lesson_id")
            if id_matches:
                existing = id_matches[0]
                if existing.invalidated:
                    raise ValueError("lesson_record_once_lesson_id_invalidated")
                if existing.normalized_signature != signature:
                    raise ValueError("lesson_record_once_lesson_id_signature_mismatch")
                existing_card = load_lesson_card(self._store, existing.artifact_ref)
                if (
                    existing_card.lesson_id != normalized_card.lesson_id
                    or _normalized_signature(existing_card) != signature
                ):
                    raise ValueError("lesson_record_once_existing_card_mismatch")
                return existing.artifact_ref, False

            if any(entry.normalized_signature == signature for entry in snapshot.entries):
                raise ValueError("lesson_record_once_normalized_signature_collision")

            if required_insert_ref is None:
                raise ValueError("lesson_record_once_required_insert_ref_missing")
            if (
                type(required_insert_ref) is not ArtifactRef
                or required_insert_ref.kind != _LESSON_CARD_KIND
                or required_insert_ref.media_type != "application/json"
                or required_insert_ref.manifest_profile_sha256 is None
            ):
                raise ValueError("lesson_record_once_required_insert_ref_invalid")
            try:
                selected_ref_report = self._store.verify(required_insert_ref)
            except (OSError, TypeError, ValueError):
                raise ValueError("lesson_record_once_required_insert_ref_not_verified") from None
            if not selected_ref_report.ok:
                raise ValueError("lesson_record_once_required_insert_ref_not_verified")

            card_ref = self._record_local_locked(
                card,
                target=target,
                inputs=inputs,
                snapshot=snapshot,
                expected_card_ref=required_insert_ref,
            )
            return card_ref, True

    def record_predictive_assessment(
        self,
        evidence_ref: ArtifactRef,
        *,
        candidate_ref: ArtifactRef,
        prior_lesson_ref: ArtifactRef | None,
        context: TransferContext,
    ) -> ArtifactRef:
        """Write a candidate-only lesson from a new selected predictive observation.

        Args:
            evidence_ref: Exact current predictive evidence verified against numerical inputs.
            candidate_ref: The exact candidate source selected by the evidence report.
            prior_lesson_ref: Current assessed lesson to supersede, if there is one.
            context: Destination whose tenant must resolve through the live owner.

        Returns:
            The selected immutable lesson with its current basis and predecessor edges.
        """
        from polisyos.core.artifacts import read_core_manifest_profile

        target = resolve_transfer_context(transfer_context=context)
        if target.tenant_scope_status is not TransferTenantScopeStatus.AUTHENTICATED:
            raise ValueError("predictive lesson requires live authenticated scope")
        basis = self._selected_predictive_basis(evidence_ref)
        if (
            str(candidate_ref.artifact_id) != basis.candidate_id
            or candidate_ref.manifest_profile_sha256 != basis.candidate_profile
            or basis.observed_at > target.timestamp
        ):
            raise ValueError("selected evidence does not match the lesson subject or cutoff")
        read_core_manifest_profile(self._store, candidate_ref)

        with _lesson_index_write_lock(self._index_path_for_context(target)):
            return self._record_predictive_assessment_locked(
                evidence_ref=evidence_ref,
                basis=basis,
                prior_lesson_ref=prior_lesson_ref,
                target=target,
            )

    def _record_predictive_assessment_locked(
        self,
        *,
        evidence_ref: ArtifactRef,
        basis: _PredictiveLessonBasis,
        prior_lesson_ref: ArtifactRef | None,
        target: TransferContext,
    ) -> ArtifactRef:
        """Replace one selected predictive assessment under its namespace lock."""
        snapshot = self.index_snapshot(context=target)
        previous = next(
            (
                entry
                for entry in snapshot.entries
                if entry.failure_type == _PREDICTIVE_LESSON_TYPE
                and not entry.invalidated
                and entry.candidate_hash == basis.candidate_id
            ),
            None,
        )
        inputs = [input_ref_from_artifact_ref(evidence_ref, role=_SELECTED_ASSESSMENT)]
        if prior_lesson_ref is not None:
            if previous is None or previous.artifact_ref != prior_lesson_ref:
                raise ValueError("current predictive lesson predecessor is not selected")
            old_card = load_lesson_card(self._store, previous.artifact_ref)
            old_basis = self._predictive_card_basis(previous.artifact_ref, old_card)
            if (
                old_basis.selected_subject != basis.selected_subject
                or old_basis.method != basis.method
                or tuple(name for name, _ in old_basis.observed_rows)
                != tuple(name for name, _ in basis.observed_rows)
            ):
                raise ValueError("predictive lesson assessment subject changed")
            if (
                basis.observed_at <= old_basis.observed_at
                or basis.observed_data_id == old_basis.observed_data_id
                or basis.observed_rows == old_basis.observed_rows
            ):
                raise ValueError("predictive lesson reassessment requires new observations")
            previous.invalidated = True
            previous.invalidation_reason = "superseded_by_selected_predictive_assessment"
            inputs.append(input_ref_from_artifact_ref(prior_lesson_ref, role=_PREVIOUS_ASSESSMENT))
        elif previous is not None:
            raise ValueError("existing predictive lesson requires its selected predecessor")

        card = LessonCard(
            kind=LessonKind.OPPORTUNITY,
            summary="Review the recomputed outcomes for this selected predictive profile.",
            failure_type=_PREDICTIVE_LESSON_TYPE,
            stage_name="calibration_governance",
            fidelity_level=0,
            candidate_hash=basis.candidate_id,
            source_run_id=basis.report_id,
            created_at=basis.observed_at,
            confidence=0.5,
            trust_level=LessonTrustLevel.LOW_CONFIDENCE,
            tags=["predictive_interval_coverage", basis.candidate_id],
            metadata={
                "empirical_source_status": "not_established",
                "recomputed_interval_hits": basis.interval_hits,
                "recomputed_observation_count": len(basis.observed_rows),
                "prior_lesson_ref": (
                    prior_lesson_ref.model_dump(mode="json")
                    if prior_lesson_ref is not None
                    else None
                ),
            },
        )
        return self._record_local_locked(
            card,
            target=target,
            inputs=inputs,
            snapshot=snapshot,
        )

    def _selected_predictive_basis(self, ref: ArtifactRef) -> _PredictiveLessonBasis:
        """Reconcile the selected report, its observed rows, and its subject evidence."""
        from polisyos.calibration import (
            EMPIRICAL_CALIBRATION_EVIDENCE_SCHEMA_VERSION,
            EmpiricalCalibrationEvidenceRef,
            load_empirical_calibration_evidence,
        )
        from polisyos.core.artifacts import ensure_ir_artifact_store
        from polisyos.ir import load_backtest_report

        if ref.manifest_profile_sha256 is None:
            raise ValueError("predictive lesson requires selected evidence")
        typed = EmpiricalCalibrationEvidenceRef.model_validate(ref.model_dump(mode="python"))
        evidence = load_empirical_calibration_evidence(self._store, typed)
        if (
            evidence.schema_version != EMPIRICAL_CALIBRATION_EVIDENCE_SCHEMA_VERSION
            or not evidence.context_bound
            or evidence.failure_codes != ("backtest_source_not_established",)
            or evidence.observation_time is None
            or evidence.method_ref is None
            or evidence.method_version is None
            or evidence.rule_version_ref is None
            or evidence.calibration_threshold is None
            or evidence.recomputed_denominator < 1
        ):
            raise ValueError("selected evidence lacks the bounded predictive row assessment")
        ir_store = ensure_ir_artifact_store(self._store)
        manifest = ir_store.get_manifest(evidence.report_ref)
        subject_roles = ("candidate_source", "model_spec", "policy_spec", "calibration_rule")
        selected: dict[str, tuple[str, str]] = {}
        for role in (*subject_roles, "observed_data"):
            edges = [item for item in manifest.inputs if item.role == role]
            if len(edges) != 1 or edges[0].manifest_profile_sha256 is None:
                raise ValueError(
                    "selected evidence lacks an exact subject or observed-data profile"
                )
            selected[role] = (str(edges[0].artifact_id), edges[0].manifest_profile_sha256)
        report = load_backtest_report(ir_store, evidence.report_ref)
        rows = tuple(
            (row.metric_name, row.y_true)
            for scenario in report.scenarios
            for row in scenario.outcome_comparisons
            if row.within_ci is not None
        )
        if len(rows) != evidence.recomputed_denominator:
            raise ValueError("selected evidence no longer reconciles its observed rows")
        candidate_id, candidate_profile = selected["candidate_source"]
        return _PredictiveLessonBasis(
            report_id=evidence.report_id,
            observed_at=evidence.observation_time,
            candidate_id=candidate_id,
            candidate_profile=candidate_profile,
            selected_subject=tuple((role, *selected[role]) for role in subject_roles),
            method=(
                evidence.method_ref,
                evidence.method_version,
                evidence.rule_version_ref,
                evidence.calibration_threshold,
            ),
            observed_data_id=selected["observed_data"][0],
            observed_rows=rows,
            interval_hits=evidence.recomputed_numerator,
        )

    def _predictive_card_basis(self, ref: ArtifactRef, card: LessonCard) -> _PredictiveLessonBasis:
        """Check a retained lesson against its exact selected assessment and history."""
        from polisyos.calibration import EMPIRICAL_CALIBRATION_EVIDENCE_KIND
        from polisyos.core.artifacts import read_core_manifest_profile

        manifest, _ = read_core_manifest_profile(self._store, ref)
        inputs = {item.role: item for item in manifest.inputs}
        expected_roles = {_SELECTED_ASSESSMENT}
        prior_payload = card.metadata.get("prior_lesson_ref")
        if prior_payload is not None:
            prior_ref = ArtifactRef.model_validate(prior_payload)
            expected_roles.add(_PREVIOUS_ASSESSMENT)
            if prior_ref.manifest_profile_sha256 is None or inputs.get(
                _PREVIOUS_ASSESSMENT
            ) != input_ref_from_artifact_ref(prior_ref, role=_PREVIOUS_ASSESSMENT):
                raise ValueError("predictive lesson predecessor edge differs")
            prior = load_lesson_card(self._store, prior_ref)
            if (
                prior.failure_type != _PREDICTIVE_LESSON_TYPE
                or prior.candidate_hash != card.candidate_hash
                or prior.task_family != card.task_family
                or prior.domain != card.domain
                or prior.origin_tenant_hash != card.origin_tenant_hash
                or prior.origin_tenant_scope_status is not card.origin_tenant_scope_status
                or prior.created_at >= card.created_at
            ):
                raise ValueError("predictive lesson predecessor subject differs")
        if set(inputs) != expected_roles or len(inputs) != len(manifest.inputs):
            raise ValueError("predictive lesson assessment edge differs")
        selected = inputs[_SELECTED_ASSESSMENT]
        basis = self._selected_predictive_basis(
            ArtifactRef(
                artifact_id=selected.artifact_id,
                kind=EMPIRICAL_CALIBRATION_EVIDENCE_KIND,
                media_type="application/json",
                manifest_profile_sha256=selected.manifest_profile_sha256,
            )
        )
        if (
            card.candidate_hash != basis.candidate_id
            or card.created_at != basis.observed_at
            or card.source_run_id != basis.report_id
            or card.kind is not LessonKind.OPPORTUNITY
            or card.confidence != 0.5
            or card.trust_level is not LessonTrustLevel.LOW_CONFIDENCE
            or card.metadata.get("empirical_source_status") != "not_established"
            or card.metadata.get("recomputed_interval_hits") != basis.interval_hits
            or card.metadata.get("recomputed_observation_count") != len(basis.observed_rows)
        ):
            raise ValueError("predictive lesson differs from its selected assessment")
        return basis

    def _has_current_lesson_assessment(self, ref: ArtifactRef, card: LessonCard) -> bool:
        if card.failure_type != _PREDICTIVE_LESSON_TYPE:
            return True
        try:
            self._predictive_card_basis(ref, card)
        except (FileNotFoundError, ValueError, TransferScopeRefusedError):
            return False
        return True

    def _record_local(
        self,
        card: LessonCard,
        *,
        context: TransferContext | None = None,
        inputs: list[InputRef] | None = None,
        snapshot: LessonIndexSnapshot | None = None,
    ) -> ArtifactRef:
        target = resolve_transfer_context(
            transfer_context=context,
            task_family=(card.task_family if "task_family" in card.model_fields_set else None),
            domain=card.domain if "domain" in card.model_fields_set else None,
            # source_run_id describes the source card, not a declared target run.
            fallback_run_id=card.source_run_id if context is None else None,
        )
        with _lesson_index_write_lock(self._index_path_for_context(target)):
            return self._record_local_locked(
                card,
                target=target,
                inputs=inputs,
                snapshot=snapshot,
            )

    def _record_local_locked(
        self,
        card: LessonCard,
        *,
        target: TransferContext,
        inputs: list[InputRef] | None,
        snapshot: LessonIndexSnapshot | None,
        expected_card_ref: ArtifactRef | None = None,
    ) -> ArtifactRef:
        """Merge one normalized card while its selected namespace is locked."""
        normalized_card = self._normalized_card_for_write(card, target)
        card_ref = _write_lesson_card(
            self._store, normalized_card, inputs=inputs, return_selected_profile=True
        )
        if expected_card_ref is not None and card_ref != expected_card_ref:
            raise ValueError("lesson_record_once_insert_ref_mismatch")
        if snapshot is None:
            snapshot = self.index_snapshot(context=target)
        signature = _normalized_signature(normalized_card)
        now = normalized_card.created_at

        existing = next(
            (
                entry
                for entry in snapshot.entries
                if entry.normalized_signature == signature and not entry.invalidated
            ),
            None,
        )
        if existing is None:
            snapshot.entries.append(
                LessonIndexEntry(
                    lesson_id=normalized_card.lesson_id,
                    artifact_ref=card_ref,
                    normalized_signature=signature,
                    first_seen=now,
                    last_seen=now,
                    last_accessed_at=normalized_card.last_accessed_at,
                    tags=sorted(set(normalized_card.tags)),
                    card_refs=[card_ref],
                    kind=normalized_card.kind,
                    summary=normalized_card.summary,
                    failure_type=normalized_card.failure_type,
                    stage_name=normalized_card.stage_name,
                    fidelity_level=normalized_card.fidelity_level,
                    candidate_hash=normalized_card.candidate_hash,
                    confidence=normalized_card.confidence,
                    trust_level=normalized_card.trust_level,
                    task_family=normalized_card.task_family,
                    domain=normalized_card.domain,
                    provenance_weight=normalized_card.provenance_weight,
                    transfer_chain=list(normalized_card.transfer_chain),
                    origin_run_id=normalized_card.origin_run_id,
                    origin_domain=normalized_card.origin_domain,
                    origin_tenant_hash=normalized_card.origin_tenant_hash,
                    origin_tenant_scope_status=normalized_card.origin_tenant_scope_status,
                    remediation_hint=normalized_card.remediation_hint,
                )
            )
        else:
            existing.artifact_ref = card_ref
            existing.lesson_id = normalized_card.lesson_id
            existing.occurrence_count += 1
            previous_seen = timestamps.parse_iso_datetime(existing.last_seen)
            existing.last_seen = max(previous_seen, now) if previous_seen is not None else now
            existing.last_accessed_at = max(
                (
                    stamp
                    for value in (existing.last_accessed_at, normalized_card.last_accessed_at)
                    if (stamp := timestamps.parse_iso_datetime(value)) is not None
                ),
                default=None,
            )
            existing.tags = sorted(set(existing.tags) | set(normalized_card.tags))
            existing.summary = normalized_card.summary or existing.summary
            existing.candidate_hash = normalized_card.candidate_hash or existing.candidate_hash
            existing.confidence = max(existing.confidence, normalized_card.confidence)
            existing.provenance_weight = max(
                existing.provenance_weight,
                normalized_card.provenance_weight,
            )
            existing.task_family = normalized_card.task_family or existing.task_family
            existing.domain = normalized_card.domain or existing.domain
            existing.origin_run_id = existing.origin_run_id or normalized_card.origin_run_id
            existing.origin_domain = existing.origin_domain or normalized_card.origin_domain
            existing.origin_tenant_hash = (
                existing.origin_tenant_hash
                if existing.origin_tenant_hash is not None
                else normalized_card.origin_tenant_hash
            )
            existing.origin_tenant_scope_status = normalized_card.origin_tenant_scope_status
            existing.transfer_chain = (
                list(existing.transfer_chain)
                if existing.transfer_chain
                else list(normalized_card.transfer_chain)
            )
            if existing.trust_level is not LessonTrustLevel.LOCAL:
                existing.trust_level = normalized_card.trust_level
            existing.remediation_hint = (
                normalized_card.remediation_hint or existing.remediation_hint
            )
            if card_ref not in existing.card_refs:
                existing.card_refs.append(card_ref)
                existing.card_refs = existing.card_refs[-20:]

        self._persist_index(snapshot, context=target)
        return card_ref

    def query(self, context: LessonQuery) -> list[LessonCard]:
        """Return the ranked local lesson cards."""
        return [card for card, _ in self.query_with_source_refs(context)]

    def query_with_source_refs(self, context: LessonQuery) -> list[tuple[LessonCard, ArtifactRef]]:
        """Return ranked local cards with the retained refs of their selected index entries."""
        now = self._query_time(context)
        target = resolve_transfer_context(
            task_family=context.task_family,
            domain=context.domain,
            fallback_run_id=context.source_run_id or "unknown",
            tenant_hash=context.tenant_hash,
            tenant_hash_is_explicit="tenant_hash" in context.model_fields_set,
        ).model_copy(update={"timestamp": now})
        if self._should_aggregate_local_query(context):
            return self._query_local_aggregated(context, target_context=target)
        return self._query_local(context, target_context=target)

    def _attach_advisory_read(
        self,
        *,
        run: RunContext,
        request_ref: ArtifactRef,
        root: Path,
        domain: str,
        require_current: Callable[[], None],
    ) -> _AdvisoryLessonRead:
        """Attach a local read to the Runtime-owned request in an active Core run."""
        from polisyos.core.run import RunContext

        require_current()
        if (
            type(run) is not RunContext
            or not run.run_manifest.control_job_id
            or request_ref.kind != "runtime.control_job_payload.natural_language_run"
            or request_ref.manifest_profile_sha256 is None
            or not any(
                record.phase == "core"
                and record.event == "RUN_INPUT_ADDED"
                and request_ref in record.refs.inputs
                for record in run._read_active_runtime_owner_trace()
            )
        ):
            raise ValueError("advisory_lesson_active_request_not_established")
        owner = run.artifact_tenant_context()
        if owner is None:
            raise ValueError("advisory_lesson_active_owner_not_established")
        scope = TransferContext(
            task_family="policy",
            domain=domain,
            run_id=run.run_manifest.run_id,
            tenant_hash=anonymize_tenant_id(owner.tenant_id),
            tenant_scope_status=TransferTenantScopeStatus.AUTHENTICATED,
        )
        binding = _AdvisoryLessonReadBinding(run, root, scope, require_current)
        self._require_advisory_read_owner(binding)
        read = object.__new__(_AdvisoryLessonRead)
        with self._advisory_readers_lock:
            self._advisory_readers[read] = binding
        return read

    def _require_advisory_read_owner(self, binding: _AdvisoryLessonReadBinding) -> None:
        owner = binding.run.artifact_tenant_context()
        read_owner_scope = getattr(self._store, "ownership_scope_evidence", None)
        if (
            owner is None
            or not owner.cell_id
            or anonymize_tenant_id(owner.tenant_id) != binding.scope.tenant_hash
            or binding.run.run_manifest.run_id != binding.scope.run_id
            or self._root != binding.root
            or binding.root.resolve(strict=True) != binding.root
            or self._store is not binding.run.store
            or not callable(read_owner_scope)
            or read_owner_scope() != owner.model_dump(mode="json", exclude_none=True)
        ):
            raise ValueError("advisory_lesson_custody_not_established")

    def _advisory_read_scope(self, read: _AdvisoryLessonRead, *, at: datetime) -> TransferContext:
        with self._advisory_readers_lock:
            binding = (
                self._advisory_readers.get(read) if type(read) is _AdvisoryLessonRead else None
            )
        if binding is None:
            raise ValueError("advisory_lesson_read_not_issued")
        binding.require_current()
        self._require_advisory_read_owner(binding)
        resolved = binding.scope.model_copy(update={"timestamp": timestamps.ensure_utc(at)})
        index_path = self._index_path_for_context(resolved)
        if index_path.resolve() != index_path:
            raise ValueError("advisory_lesson_index_path_not_bound")
        return resolved

    def _query_advisory_with_source_refs(
        self, read: _AdvisoryLessonRead, query: LessonQuery
    ) -> list[tuple[LessonCard, ArtifactRef]]:
        scope = self._advisory_read_scope(read, at=self._query_time(query))
        if (query.tenant_hash, query.task_family, query.domain) != (
            scope.tenant_hash,
            scope.task_family,
            scope.domain,
        ) or query.tags != ["advisory_run_memory.v1"]:
            raise ValueError("advisory_lesson_query_scope_mismatch")
        return self._query_local(
            query, target_context=scope, advisory_snapshot=self._index_snapshot_for_scope(scope)
        )

    def _advisory_index_snapshot(
        self, read: _AdvisoryLessonRead, *, at: datetime
    ) -> LessonIndexSnapshot:
        return self._index_snapshot_for_scope(self._advisory_read_scope(read, at=at))

    def query_with_transfer(
        self,
        context: LessonQuery,
        *,
        target_context: TransferContext | None = None,
        policy: TransferPolicy | None = None,
    ) -> list[LessonCard]:
        if target_context is not None:
            # Query task/domain/run fields select source cards; target_context is
            # the target declaration. tenant_hash selects the namespace because
            # LessonQuery has no separate tenant-card predicate.
            active_target = resolve_transfer_context(
                transfer_context=target_context,
                tenant_hash=context.tenant_hash,
                tenant_hash_is_explicit="tenant_hash" in context.model_fields_set,
            )
        else:
            active_target = resolve_transfer_context(
                task_family=context.task_family,
                domain=context.domain,
                fallback_run_id="unknown",
                tenant_hash=context.tenant_hash,
                tenant_hash_is_explicit="tenant_hash" in context.model_fields_set,
            )
        now = self._query_time(context, target_context=target_context)
        active_target = active_target.model_copy(update={"timestamp": now})
        if self._should_use_aggregated_local_transfer_lookup(context, active_target):
            local_selection = self._query_local_aggregated(
                context, target_context=active_target, policy=policy
            )
            return [card for card, _ in local_selection[: context.limit]]

        local_selection = self._query_local(
            context,
            target_context=active_target,
            policy=policy,
            select_transfer_source_domain=True,
        )
        results = [card for card, _ in local_selection]
        if len(results) >= context.limit:
            return results[: context.limit]

        transfer_bundle = self._find_transfer_candidates(
            context,
            target_context=active_target,
            policy=policy,
            candidate_limit=None,
            exclude_cards=results,
        )
        blocking_refusals = [
            refusal
            for refusal in transfer_bundle.scope_refusals
            if refusal.reason is not TransferScopeRefusalReason.CROSS_TENANT_NOT_AUTHORIZED
        ]
        if blocking_refusals:
            raise TransferScopeRefusedError(blocking_refusals)
        for candidate in transfer_bundle.candidates:
            materialized = self.materialize_transfer(
                candidate,
                target_context=active_target,
                query=context,
                policy=policy,
            )
            if materialized is None:
                continue
            results.append(materialized)
            if len(results) >= context.limit:
                break
        return results[: context.limit]

    def find_transfer_candidates(
        self,
        context: LessonQuery,
        *,
        target_context: TransferContext,
        policy: TransferPolicy | None = None,
        exclude_cards: Iterable[LessonCard] = (),
    ) -> LessonTransferBundle:
        """Return ordered source candidates, excluding repeated original evidence."""
        return self._find_transfer_candidates(
            context,
            target_context=target_context,
            policy=policy,
            candidate_limit=context.limit,
            exclude_cards=exclude_cards,
        )

    def _find_transfer_candidates(
        self,
        context: LessonQuery,
        *,
        target_context: TransferContext,
        policy: TransferPolicy | None = None,
        candidate_limit: int | None,
        exclude_cards: Iterable[LessonCard] = (),
    ) -> LessonTransferBundle:
        """Select source candidates, optionally retaining the complete set.

        A final query defers its result quota until projected trust and
        confidence are recomputed. Direct candidate inspection remains bounded
        by the caller's query limit.
        """
        matches: list[tuple[float, datetime, LessonCard]] = []
        scope_refusals: list[TransferScopeRefusal] = []
        active_target = resolve_transfer_context(transfer_context=target_context)
        now = self._query_time(context, target_context=target_context)
        target_context = active_target.model_copy(update={"timestamp": now})
        active_policy = policy or self._transfer_policy
        target_path = self._index_path_for_context(target_context)
        for path_binding, path in self._iter_index_paths():
            if path == target_path:
                continue
            if path_binding.status != "bound":
                reason = (
                    TransferScopeRefusalReason.LEGACY_PATH_UNBOUND
                    if path_binding.status == "legacy_unbound"
                    else TransferScopeRefusalReason.MALFORMED_PATH
                )
                scope_refusals.append(_scope_refusal(path, reason))
                continue
            try:
                snapshot = self._load_index_file(path)
            except (ValueError, ValidationError):
                scope_refusals.append(
                    _scope_refusal(path, TransferScopeRefusalReason.INVALID_SOURCE_BODY)
                )
                continue
            refusal = transfer_scope_refusal(path_binding, snapshot.source_scope, path)
            if refusal is not None:
                scope_refusals.append(refusal)
                continue
            source_scope = snapshot.source_scope
            assert source_scope is not None
            if any(
                entry.task_family != source_scope.task_family
                or entry.domain != source_scope.domain
                or entry.origin_tenant_hash != source_scope.tenant_hash
                or entry.origin_tenant_scope_status != source_scope.tenant_scope_status
                for entry in snapshot.entries
            ):
                scope_refusals.append(
                    _scope_refusal(path, TransferScopeRefusalReason.ENTRY_SCOPE_MISMATCH)
                )
                continue
            for entry in self._sorted_entries(snapshot):
                if entry.invalidated:
                    continue
                if not self._entry_matches(entry, context):
                    continue
                source_context = source_scope.context(run_id=entry.origin_run_id or entry.lesson_id)
                if source_context.tenant_scope_status is not target_context.tenant_scope_status:
                    reason = (
                        TransferScopeRefusalReason.TENANT_SCOPE_UNKNOWN
                        if TransferTenantScopeStatus.UNKNOWN
                        in {source_context.tenant_scope_status, target_context.tenant_scope_status}
                        else TransferScopeRefusalReason.TENANT_SCOPE_STATUS_MISMATCH
                    )
                    scope_refusals.append(_scope_refusal(path, reason))
                    continue
                cross_tenant_allowed = (
                    active_policy.allow_cross_tenant
                    and active_policy.allow_cross_domain
                    and target_context.cross_tenant_opt_in
                    and source_context.tenant_scope_status
                    is TransferTenantScopeStatus.AUTHENTICATED
                    and target_context.tenant_scope_status
                    is TransferTenantScopeStatus.AUTHENTICATED
                )
                if (
                    source_context.tenant_hash != target_context.tenant_hash
                    and not cross_tenant_allowed
                ):
                    scope_refusals.append(
                        _scope_refusal(
                            path,
                            TransferScopeRefusalReason.CROSS_TENANT_NOT_AUTHORIZED,
                        )
                    )
                    continue
                try:
                    card = self._materialize_query_card(
                        entry,
                        now=now,
                        source_context=source_context,
                        ttl_days=active_policy.ttl_days,
                        for_transfer=True,
                    )
                except TransferScopeRefusedError as exc:
                    scope_refusals.extend(exc.refusals)
                    continue
                if card is None:
                    continue
                weight = min(
                    card.provenance_weight,
                    compute_provenance_weight(
                        source_context,
                        target_context,
                        created_at=card.created_at,
                        policy=active_policy,
                    ),
                )
                if weight <= 0.0:
                    continue
                if not self._revalidate_transfer(card, context, target_context=target_context):
                    continue
                matches.append(
                    (weight, card.created_at, card.model_copy(update={"provenance_weight": weight}))
                )

        matches.sort(key=lambda item: (item[0], item[1].timestamp()), reverse=True)
        blocking_refusals = [
            refusal
            for refusal in scope_refusals
            if refusal.reason is not TransferScopeRefusalReason.CROSS_TENANT_NOT_AUTHORIZED
        ]
        seen = {self._evidence_identity(card) for card in exclude_cards}
        candidates: list[LessonCard] = []
        for _, _, card in matches:
            identity = self._evidence_identity(card)
            if identity in seen:
                continue
            seen.add(identity)
            candidates.append(card)
            if candidate_limit is not None and len(candidates) >= candidate_limit:
                break
        return LessonTransferBundle(
            candidates=[] if blocking_refusals else candidates,
            scope_refusals=scope_refusals,
            target_tenant_scope_status=target_context.tenant_scope_status,
        )

    def materialize_transfer(
        self,
        card: LessonCard,
        *,
        target_context: TransferContext,
        query: LessonQuery | None = None,
        policy: TransferPolicy | None = None,
    ) -> LessonCard | None:
        # Source provenance is verified from the stored source record; it is not
        # an additional declaration of the destination TransferContext.
        active_target = resolve_transfer_context(transfer_context=target_context)
        now = self._query_time(query or LessonQuery(), target_context=target_context)
        target_context = active_target.model_copy(update={"timestamp": now})
        active_policy = policy or self._transfer_policy
        source_binding = self._verified_source_binding_for_card(card)
        if source_binding is None:
            raise TransferScopeRefusedError(
                [
                    _scope_refusal(
                        Path(card.lesson_id), TransferScopeRefusalReason.SOURCE_BINDING_MISSING
                    )
                ]
            )
        source_scope, source_entry = source_binding
        source_context = source_scope.context(run_id=card.origin_run_id or card.source_run_id)
        if self._index_path_for_context(source_context) == self._index_path_for_context(
            target_context
        ):
            return None
        effective_card = self._materialize_query_card(
            source_entry,
            now=now,
            source_context=source_context,
            ttl_days=active_policy.ttl_days,
            for_transfer=True,
        )
        if effective_card is None:
            return None
        # A caller may present an already-demoted candidate; never raise it.
        effective_card = effective_card.model_copy(
            update={
                "confidence": min(effective_card.confidence, card.confidence),
                "trust_level": (
                    LessonTrustLevel.LOW_CONFIDENCE
                    if card.trust_level is LessonTrustLevel.LOW_CONFIDENCE
                    else effective_card.trust_level
                ),
            }
        )
        weight = min(
            effective_card.provenance_weight,
            compute_provenance_weight(
                source_context,
                target_context,
                created_at=effective_card.created_at,
                policy=active_policy,
            ),
        )
        if weight <= 0.0:
            return None
        if query is not None and not self._revalidate_transfer(
            effective_card,
            query,
            target_context=target_context,
        ):
            return None

        transfer_hop = build_transfer_hop(
            source_context,
            target_context,
            provenance_weight=weight,
        )
        materialized = self._normalize_card(
            effective_card.model_copy(
                update={
                    "lesson_id": uuid4().hex,
                    "task_family": target_context.task_family,
                    "domain": target_context.domain,
                    "trust_level": (
                        LessonTrustLevel.TRANSFERRED
                        if weight >= 0.5
                        and effective_card.trust_level is not LessonTrustLevel.LOW_CONFIDENCE
                        else LessonTrustLevel.LOW_CONFIDENCE
                    ),
                    "provenance_weight": weight,
                    "last_accessed_at": datetime.now(UTC),
                    "transfer_chain": [*card.transfer_chain, transfer_hop],
                    "metadata": {
                        **card.metadata,
                        "materialized_transfer": True,
                    },
                }
            ),
            resolved_context=target_context,
        )
        if query is not None and not self._matches_materialized_transfer(materialized, query):
            return None
        from polisyos.core.artifacts import artifact_ref_for_manifest, read_core_manifest_profile

        source_manifest, _ = read_core_manifest_profile(self._store, source_entry.artifact_ref)
        source_ref = artifact_ref_for_manifest(source_manifest)
        self._record_local(
            materialized,
            context=target_context,
            inputs=[
                InputRef(
                    artifact_id=source_ref.artifact_id,
                    manifest_profile_sha256=source_ref.manifest_profile_sha256,
                    role=_LESSON_TRANSFER_SOURCE_ROLE,
                )
            ],
        )
        return materialized

    def top_patterns(
        self,
        limit: int = 5,
        *,
        context: TransferContext | None = None,
        as_of: datetime | None = None,
    ) -> list[LessonPattern]:
        """Project effective grades from exact cards without recording lesson use."""
        now = self._query_time(LessonQuery(as_of=as_of), target_context=context)
        active_context = resolve_transfer_context(transfer_context=context)
        snapshot = self.index_snapshot(context=context)
        patterns: list[LessonPattern] = []
        for entry in self._sorted_entries(snapshot):
            if entry.invalidated:
                continue
            recorded = load_lesson_card(self._store, entry.artifact_ref)
            source_context = (
                active_context.model_copy(
                    update={"task_family": entry.task_family, "domain": entry.domain}
                )
                if context is None
                else active_context
            )
            effective = self._materialize_query_card(
                entry, now=now, source_context=source_context, recorded_card=recorded
            )
            if effective is None and any(
                stamp is not None and stamp > now
                for stamp in (
                    timestamps.parse_iso_datetime(entry.last_seen),
                    timestamps.parse_iso_datetime(recorded.created_at),
                )
            ):
                continue
            patterns.append(
                _pattern_from_entry(
                    entry,
                    historical=recorded,
                    effective=effective,
                    as_of=now if effective is not None else None,
                    evidence_anchor=(
                        self._evidence_anchor(entry, effective) if effective is not None else None
                    ),
                )
            )
            if len(patterns) >= limit:
                break
        return patterns

    @classmethod
    def historical_patterns(
        cls,
        snapshot: LessonIndexSnapshot,
        limit: int = 5,
        *,
        context: TransferContext | None = None,
        as_of: datetime | None = None,
    ) -> list[LessonPattern]:
        """Project a scoped index snapshot without claiming effective card grades."""
        now = cls._query_time(LessonQuery(as_of=as_of), target_context=context)
        if not snapshot.entries:
            return []
        locator = Path("lesson_index_snapshot")
        scope = cls._bound_snapshot_scope(snapshot, locator)
        active = resolve_transfer_context(transfer_context=context)
        if (
            scope.tenant_hash != active.tenant_hash
            or scope.tenant_scope_status is not active.tenant_scope_status
        ):
            raise TransferScopeRefusedError(
                [_scope_refusal(locator, TransferScopeRefusalReason.CROSS_TENANT_NOT_AUTHORIZED)]
            )
        if context is not None and scope != TransferSourceScope.from_context(active):
            raise TransferScopeRefusedError(
                [_scope_refusal(locator, TransferScopeRefusalReason.PATH_BODY_MISMATCH)]
            )
        patterns: list[LessonPattern] = []
        for entry in sorted(snapshot.entries, key=cls._entry_priority):
            if entry.invalidated or any(
                stamp is not None and stamp > now
                for stamp in (
                    timestamps.parse_iso_datetime(entry.first_seen),
                    timestamps.parse_iso_datetime(entry.last_seen),
                )
            ):
                continue
            patterns.append(_pattern_from_entry(entry, historical=entry))
            if len(patterns) >= limit:
                break
        return patterns

    def invalidate(self, lesson_id: str, reason: str) -> bool:
        for path_binding, path in self._iter_index_paths():
            with _lesson_index_write_lock(path):
                snapshot = self._load_scoped_index(path_binding, path)
                for entry in snapshot.entries:
                    if entry.lesson_id != lesson_id:
                        continue
                    entry.invalidated = True
                    entry.invalidation_reason = reason
                    scope = snapshot.source_scope
                    assert scope is not None
                    self._persist_index(snapshot, context=scope.context(), path=path)
                    return True
        return False

    def garbage_collect(self, ttl_days: int | None = None) -> int:
        active_ttl = max(1, int(ttl_days or self._transfer_policy.ttl_days))
        now = datetime.now(UTC)
        archive_cutoff = now - timedelta(days=active_ttl * 2)
        removed = 0
        for path_binding, path in self._iter_index_paths():
            with _lesson_index_write_lock(path):
                snapshot = self._load_scoped_index(path_binding, path)
                namespace_context = (
                    snapshot.source_scope.context() if snapshot.source_scope else None
                )
                if namespace_context is None:
                    raise TransferScopeRefusedError(
                        [_scope_refusal(path, TransferScopeRefusalReason.LEGACY_PATH_UNBOUND)]
                    )
                previous_entries = snapshot.entries
                snapshot.entries = [
                    self._demoted_entry(entry, ttl_days=active_ttl, now=now)
                    for entry in snapshot.entries
                    if not entry.invalidated
                    and (
                        (activity_anchor := self._activity_anchor(entry)) is None
                        or activity_anchor >= archive_cutoff
                    )
                ]
                removed += len(previous_entries) - len(snapshot.entries)
                if snapshot.entries != previous_entries:
                    self._persist_index(snapshot, context=namespace_context, path=path)
        return removed

    def snapshot_ref(self) -> ArtifactRef | None:
        return self._last_snapshot_ref

    def index_snapshot(
        self,
        *,
        context: TransferContext | None = None,
    ) -> LessonIndexSnapshot:
        if context is None:
            active_context = resolve_transfer_context()
            return self._aggregate_local_snapshot(target_context=active_context)
        return self._index_snapshot_for_scope(resolve_transfer_context(transfer_context=context))

    def _index_snapshot_for_scope(self, active_context: TransferContext) -> LessonIndexSnapshot:
        path = self._index_path_for_context(active_context)
        legacy_path = self._legacy_index_path_for_context(active_context)
        if legacy_path.exists():
            raise TransferScopeRefusedError(
                [_scope_refusal(legacy_path, TransferScopeRefusalReason.LEGACY_PATH_UNBOUND)]
            )
        expected_scope = TransferSourceScope.from_context(active_context)
        if not path.exists():
            return LessonIndexSnapshot(
                schema_version="3.0",
                task_family=active_context.task_family,
                domain=active_context.domain,
                source_scope=expected_scope,
            )
        try:
            snapshot = self._load_index_file(path)
        except (ValueError, ValidationError):
            raise TransferScopeRefusedError(
                [_scope_refusal(path, TransferScopeRefusalReason.INVALID_SOURCE_BODY)]
            ) from None
        binding = decode_transfer_scope_path(path.relative_to(self._root).parts[:-1])
        refusal = transfer_scope_refusal(binding, snapshot.source_scope, path)
        if refusal is not None:
            raise TransferScopeRefusedError([refusal])
        if snapshot.source_scope != expected_scope:
            raise TransferScopeRefusedError(
                [_scope_refusal(path, TransferScopeRefusalReason.PATH_BODY_MISMATCH)]
            )
        if (
            snapshot.task_family != expected_scope.task_family
            or snapshot.domain != expected_scope.domain
        ):
            raise TransferScopeRefusedError(
                [_scope_refusal(path, TransferScopeRefusalReason.PATH_BODY_MISMATCH)]
            )
        return snapshot

    def _query_local(
        self,
        query: LessonQuery,
        *,
        target_context: TransferContext,
        policy: TransferPolicy | None = None,
        select_transfer_source_domain: bool = False,
        advisory_snapshot: LessonIndexSnapshot | None = None,
    ) -> list[tuple[LessonCard, ArtifactRef]]:
        now = self._query_time(query, target_context=target_context)
        accessed_at = datetime.now(UTC)
        snapshot = (
            advisory_snapshot
            if advisory_snapshot is not None
            else self.index_snapshot(context=target_context)
        )
        source_domain = query.domain if select_transfer_source_domain else None
        card_query = query.model_copy(update={"domain": None}) if source_domain else query
        results: list[tuple[LessonCard, ArtifactRef]] = []
        for entry in self._sorted_entries(snapshot):
            if entry.invalidated:
                continue
            if not self._entry_matches(entry, card_query):
                continue
            card = self._materialize_query_card(
                entry,
                now=now,
                source_context=target_context,
                ttl_days=policy.ttl_days if policy is not None else None,
                accessed_at=accessed_at,
                source_domain=source_domain,
            )
            if card is None or not self._matches_query(card, card_query):
                continue
            results.append((card, entry.artifact_ref))
            if advisory_snapshot is None:
                self._record_access(
                    entry,
                    index_path=self._index_path_for_context(target_context),
                    now=accessed_at,
                )
            if len(results) >= query.limit:
                break
        return results

    def _query_local_aggregated(
        self,
        query: LessonQuery,
        *,
        target_context: TransferContext,
        policy: TransferPolicy | None = None,
    ) -> list[tuple[LessonCard, ArtifactRef]]:
        now = self._query_time(query, target_context=target_context)
        accessed_at = datetime.now(UTC)
        candidates: list[
            tuple[
                tuple[bool, float, int, float],
                LessonIndexEntry,
                TransferContext,
            ]
        ] = []
        for path_binding, path in self._iter_index_paths():
            snapshot = self._load_scoped_index(path_binding, path)
            namespace_context = snapshot.source_scope.context() if snapshot.source_scope else None
            if namespace_context is None:
                raise TransferScopeRefusedError(
                    [_scope_refusal(path, TransferScopeRefusalReason.LEGACY_PATH_UNBOUND)]
                )
            scope = snapshot.source_scope
            assert scope is not None
            if (
                scope.tenant_hash != target_context.tenant_hash
                or scope.tenant_scope_status is not target_context.tenant_scope_status
            ):
                continue
            for entry in snapshot.entries:
                if entry.invalidated:
                    continue
                if not self._entry_matches(entry, query):
                    continue
                candidates.append((self._entry_priority(entry), entry, namespace_context))

        results: list[tuple[LessonCard, ArtifactRef]] = []
        seen: set[bytes] = set()
        for _, entry, namespace_context in sorted(candidates, key=lambda item: item[0]):
            card = self._materialize_query_card(
                entry,
                now=now,
                source_context=namespace_context,
                ttl_days=policy.ttl_days if policy is not None else None,
                accessed_at=accessed_at,
            )
            if card is None or not self._matches_query(card, query):
                continue
            identity = self._evidence_identity(card)
            if identity in seen:
                continue
            seen.add(identity)
            results.append((card, entry.artifact_ref))
            self._record_access(
                entry,
                index_path=self._index_path_for_context(namespace_context),
                now=accessed_at,
            )
            if len(results) >= query.limit:
                break
        return results

    def _aggregate_local_snapshot(
        self,
        *,
        target_context: TransferContext,
    ) -> LessonIndexSnapshot:
        snapshots: list[LessonIndexSnapshot] = []
        for binding, path in self._iter_index_paths():
            snapshot = self._load_scoped_index(binding, path)
            scope = snapshot.source_scope
            assert scope is not None
            if (
                scope.tenant_hash == target_context.tenant_hash
                and scope.tenant_scope_status is target_context.tenant_scope_status
            ):
                snapshots.append(snapshot)
        if not snapshots:
            return LessonIndexSnapshot(
                schema_version="3.0",
                task_family=target_context.task_family,
                domain=target_context.domain,
            )
        task_families = {snapshot.task_family for snapshot in snapshots if snapshot.task_family}
        domains = {snapshot.domain for snapshot in snapshots if snapshot.domain}
        latest_created_at = max(snapshot.snapshot_created_at for snapshot in snapshots)
        return LessonIndexSnapshot(
            snapshot_created_at=latest_created_at,
            task_family=task_families.pop() if len(task_families) == 1 else "aggregated",
            domain=domains.pop() if len(domains) == 1 else "aggregated_local",
            entries=[entry for snapshot in snapshots for entry in snapshot.entries],
        )

    @staticmethod
    def _should_aggregate_local_query(query: LessonQuery) -> bool:
        return not any(
            (
                query.domain,
                query.source_run_id,
                "tenant_hash" in query.model_fields_set,
            )
        )

    @classmethod
    def _should_use_aggregated_local_transfer_lookup(
        cls,
        query: LessonQuery,
        target_context: TransferContext,
    ) -> bool:
        return cls._should_aggregate_local_query(query) and (
            target_context.tenant_hash is None and target_context.domain.startswith("isolated::")
        )

    def _entry_matches(
        self,
        entry: LessonIndexEntry,
        query: LessonQuery,
    ) -> bool:
        return self._matches_query(
            entry,
            query,
            include_trust=False,
        )

    @staticmethod
    def _matches_materialized_transfer(
        record: LessonCard,
        query: LessonQuery,
    ) -> bool:
        """Apply effective result filters after source selection.

        Source identity and content selectors are checked against the
        original card before projection. The materialized result can
        change trust; these predicates govern its effective quality.
        """
        if query.trust_levels and record.trust_level not in set(query.trust_levels):
            return False
        return float(record.confidence) >= float(query.min_confidence)

    @staticmethod
    def _matches_query(
        record: LessonCard | LessonIndexEntry,
        query: LessonQuery,
        *,
        include_trust: bool = True,
    ) -> bool:
        """Apply query predicates to the record at the current pipeline stage.

        Index entries skip source-run and trust checks because the index does
        not own the effective card status and transfer may change trust. The
        domain predicate follows the record being evaluated: a source record
        before projection, or a persisted target record on a local read.
        origin_domain remains provenance and never replaces the record domain.
        """

        if query.failure_type and record.failure_type != query.failure_type:
            return False
        if query.stage_name and record.stage_name != query.stage_name:
            return False
        if query.fidelity_level is not None and record.fidelity_level != query.fidelity_level:
            return False
        if query.candidate_hash and record.candidate_hash != query.candidate_hash:
            return False
        if query.task_family and record.task_family != query.task_family:
            return False
        if query.domain and record.domain != query.domain:
            return False
        if query.source_run_id and isinstance(record, LessonCard):
            if record.source_run_id != query.source_run_id:
                return False
        if (
            include_trust
            and query.trust_levels
            and record.trust_level not in set(query.trust_levels)
        ):
            return False
        if float(record.confidence) < float(query.min_confidence):
            return False
        tag_filter = {tag for tag in query.tags if tag}
        if tag_filter:
            overlap = len(set(record.tags) & tag_filter)
            if overlap < query.min_tag_overlap:
                return False
        return True

    def _materialize_query_card(
        self,
        entry: LessonIndexEntry,
        *,
        now: datetime,
        source_context: TransferContext,
        ttl_days: int | None = None,
        accessed_at: datetime | None = None,
        for_transfer: bool = False,
        recorded_card: LessonCard | None = None,
        source_domain: str | None = None,
    ) -> LessonCard | None:
        card = (
            recorded_card
            if recorded_card is not None
            else load_lesson_card(self._store, entry.artifact_ref)
        )
        if (
            entry.task_family != source_context.task_family
            or entry.domain != source_context.domain
            or entry.origin_tenant_hash != source_context.tenant_hash
            or entry.origin_tenant_scope_status is not source_context.tenant_scope_status
            or card.task_family != entry.task_family
            or card.domain != entry.domain
            or card.origin_tenant_hash != entry.origin_tenant_hash
            or card.origin_tenant_scope_status is not entry.origin_tenant_scope_status
        ):
            raise TransferScopeRefusedError(
                [
                    _scope_refusal(
                        Path(str(entry.artifact_ref)),
                        TransferScopeRefusalReason.ENTRY_SCOPE_MISMATCH,
                    )
                ]
            )
        normalized = self._normalize_card(card, resolved_context=source_context)
        selected_transfer_source = None
        if normalized.transfer_chain or normalized.metadata.get("materialized_transfer"):
            selected_transfer_source = self._active_transfer_parent(entry.artifact_ref, normalized)
            if selected_transfer_source is None:
                return None
        elif not self._has_current_lesson_assessment(entry.artifact_ref, normalized):
            return None
        selected_domain = (
            selected_transfer_source.domain
            if selected_transfer_source is not None
            else normalized.domain
        )
        if source_domain is not None and source_domain != selected_domain:
            return None
        evidence_anchor = self._evidence_anchor(entry, normalized)
        if evidence_anchor is None or evidence_anchor > now:
            return None
        active_ttl_days = self._transfer_policy.ttl_days if ttl_days is None else ttl_days
        provenance_weight = entry.provenance_weight
        if selected_transfer_source is not None:
            # Apply the age law once to the weakest verified scope in the chain.
            # Historical admission weights cap the result without ageing twice.
            provenance_weight = min(
                provenance_weight,
                card.provenance_weight,
                _retained_transfer_provenance_weight(
                    normalized.transfer_chain,
                    created_at=evidence_anchor,
                    as_of=now,
                    ttl_days=active_ttl_days,
                ),
            )
            if provenance_weight <= 0.0:
                return None
        # A transfer carries the selected card without the source aggregate's other occurrences.
        age = now - (normalized.created_at if for_transfer else evidence_anchor)
        trust_level = normalized.trust_level
        confidence = normalized.confidence
        if age > timedelta(days=active_ttl_days):
            trust_level = LessonTrustLevel.LOW_CONFIDENCE
            confidence = min(confidence, 0.5)
        return normalized.model_copy(
            update={
                "trust_level": trust_level,
                "confidence": confidence,
                "last_accessed_at": accessed_at or datetime.now(UTC),
                "provenance_weight": provenance_weight,
            }
        )

    def _active_transfer_parent(self, ref: ArtifactRef, card: LessonCard) -> LessonCard | None:
        """Reopen every selected transfer hop and require its active source record."""
        current, current_ref = card, ref
        direct_parent = None
        for _ in card.transfer_chain:
            resolved = self._resolve_transfer_parent(current_ref, current)
            if resolved is None:
                return None
            current, current_ref = resolved
            if direct_parent is None:
                direct_parent = current
        return direct_parent if self._has_current_lesson_assessment(current_ref, current) else None

    def _resolve_transfer_parent(
        self,
        ref: ArtifactRef,
        card: LessonCard,
    ) -> tuple[LessonCard, ArtifactRef] | None:
        """Resolve the selected CAS input in its original live index namespace."""
        from polisyos.core.artifacts import artifact_ref_for_manifest, read_core_manifest_profile

        hop = card.transfer_chain[-1]
        if (
            hop.to_task_family != card.task_family
            or hop.to_domain != card.domain
            or hop.target_tenant_hash != card.origin_tenant_hash
            or hop.target_tenant_scope_status is not card.origin_tenant_scope_status
        ):
            return None
        try:
            manifest, _ = read_core_manifest_profile(self._store, ref)
            parents = [
                item for item in manifest.inputs if item.role == _LESSON_TRANSFER_SOURCE_ROLE
            ]
            if len(parents) != 1 or parents[0].manifest_profile_sha256 is None:
                return None
            edge = parents[0]
            source = TransferContext(
                task_family=hop.from_task_family,
                domain=hop.from_domain,
                run_id=hop.source_run_id,
                tenant_hash=hop.source_tenant_hash,
                tenant_scope_status=hop.source_tenant_scope_status,
            )
            parts = transfer_scope_path_parts(source)
            snapshot = self._load_scoped_index(
                decode_transfer_scope_path(parts), self._root.joinpath(*parts, "index.json")
            )
            entry = next(
                (
                    row
                    for row in snapshot.entries
                    if not row.invalidated and row.artifact_ref.artifact_id == edge.artifact_id
                ),
                None,
            )
            if entry is None:
                return None
            source_manifest, _ = read_core_manifest_profile(self._store, entry.artifact_ref)
            source_ref = artifact_ref_for_manifest(source_manifest)
            if source_ref.manifest_profile_sha256 != edge.manifest_profile_sha256:
                return None
            parent = load_lesson_card(self._store, source_ref)
        except (FileNotFoundError, ValueError, TransferScopeRefusedError):
            return None
        if (
            parent.lesson_id != entry.lesson_id
            or parent.transfer_chain != card.transfer_chain[:-1]
            or parent.task_family != source.task_family
            or parent.domain != source.domain
            or parent.origin_tenant_hash != source.tenant_hash
            or parent.origin_tenant_scope_status is not source.tenant_scope_status
            or card.confidence > parent.confidence
            or hop.source_run_id != (parent.origin_run_id or parent.source_run_id)
        ):
            return None
        origin_projection = card.model_copy(
            update={
                "schema_version": parent.schema_version,
                "confidence": parent.confidence,
                "origin_tenant_hash": parent.origin_tenant_hash,
                "origin_tenant_scope_status": parent.origin_tenant_scope_status,
            }
        )
        if self._evidence_identity(parent) != self._evidence_identity(origin_projection):
            return None
        return parent, source_ref

    @staticmethod
    def _query_time(
        query: LessonQuery, *, target_context: TransferContext | None = None
    ) -> datetime:
        """Bind one evidence cutoff across routes before reading or writing."""
        declared_as_of = timestamps.ensure_utc(query.as_of) if query.as_of is not None else None
        target_time = (
            timestamps.ensure_utc(target_context.timestamp)
            if target_context is not None and "timestamp" in target_context.model_fields_set
            else None
        )
        if declared_as_of is not None and target_time is not None and declared_as_of != target_time:
            raise ValueError("Lesson query as-of conflicts with the target context timestamp")
        return declared_as_of or target_time or datetime.now(UTC)

    @staticmethod
    def _evidence_identity(card: LessonCard) -> bytes:
        """Retain source content/scope while excluding route and access projections."""
        evidence = card.model_dump(
            mode="python",
            exclude={
                "lesson_id",
                "domain",
                "trust_level",
                "provenance_weight",
                "last_accessed_at",
                "transfer_chain",
            },
        )
        evidence["metadata"].pop("materialized_transfer", None)
        return to_canonical_bytes(evidence, CanonSpec(forbid_floats=False, exclude_none=False))

    def _verified_source_binding_for_card(
        self,
        candidate: LessonCard,
    ) -> tuple[TransferSourceScope, LessonIndexEntry] | None:
        """Resolve a candidate to one unambiguous persisted source binding."""

        candidate_payload = candidate.model_dump(mode="json")
        for derived_field in ("provenance_weight", "last_accessed_at", "trust_level", "confidence"):
            candidate_payload.pop(derived_field, None)
        matches: list[tuple[TransferSourceScope, LessonIndexEntry]] = []
        for binding, path in self._iter_index_paths():
            if binding.status != "bound":
                continue
            snapshot = self._load_scoped_index(binding, path)
            scope = snapshot.source_scope
            if scope is None:
                continue
            for entry in snapshot.entries:
                if entry.invalidated or entry.lesson_id != candidate.lesson_id:
                    continue
                if (
                    entry.task_family != candidate.task_family
                    or entry.domain != candidate.domain
                    or entry.origin_run_id != candidate.origin_run_id
                    or entry.origin_domain != candidate.origin_domain
                    or entry.origin_tenant_hash != candidate.origin_tenant_hash
                    or entry.origin_tenant_scope_status is not candidate.origin_tenant_scope_status
                ):
                    continue
                stored = load_lesson_card(self._store, entry.artifact_ref)
                stored_payload = stored.model_dump(mode="json")
                for derived_field in (
                    "provenance_weight",
                    "last_accessed_at",
                    "trust_level",
                    "confidence",
                ):
                    stored_payload.pop(derived_field, None)
                if stored_payload != candidate_payload:
                    continue
                if candidate.trust_level == stored.trust_level:
                    if candidate.confidence > stored.confidence:
                        continue
                elif (
                    candidate.trust_level is not LessonTrustLevel.LOW_CONFIDENCE
                    or candidate.confidence > min(stored.confidence, 0.5)
                ):
                    continue
                if (
                    stored.task_family != scope.task_family
                    or stored.domain != scope.domain
                    or stored.origin_tenant_hash != scope.tenant_hash
                    or stored.origin_tenant_scope_status is not scope.tenant_scope_status
                ):
                    raise TransferScopeRefusedError(
                        [_scope_refusal(path, TransferScopeRefusalReason.ENTRY_SCOPE_MISMATCH)]
                    )
                matches.append((scope, entry))
        if not matches:
            return None
        binding = matches[0]
        return binding if all(item == binding for item in matches[1:]) else None

    def _normalize_card(
        self,
        card: LessonCard,
        *,
        resolved_context: TransferContext | None = None,
    ) -> LessonCard:
        if resolved_context is None:
            active_context = resolve_transfer_context(
                task_family=card.task_family,
                domain=card.domain,
                fallback_run_id=card.source_run_id,
                tenant_hash=card.origin_tenant_hash,
                tenant_hash_is_explicit=card.origin_tenant_hash is not None,
            )
        else:
            # Callers pass either a freshly resolved request context or a source
            # scope whose path, body, index rows, and CAS card were verified at intake.
            # Re-resolving a verified source against the live destination AccessScope
            # would conflate the two owners during an authorized cross-tenant transfer.
            active_context = resolved_context
        update: dict[str, Any] = {
            "task_family": (
                active_context.task_family
                if resolved_context is not None
                else (card.task_family or active_context.task_family)
            ),
            "domain": (
                active_context.domain
                if resolved_context is not None
                else (card.domain or active_context.domain)
            ),
            "origin_run_id": card.origin_run_id or card.source_run_id,
            "origin_domain": (
                card.origin_domain
                or (card.domain if resolved_context is None else active_context.domain)
                or active_context.domain
            ),
            "origin_tenant_hash": active_context.tenant_hash,
            "origin_tenant_scope_status": active_context.tenant_scope_status,
            "provenance_weight": float(card.provenance_weight or 1.0),
        }
        if card.trust_level is LessonTrustLevel.LOCAL:
            update["provenance_weight"] = 1.0
        return card.model_copy(update=update)

    def _resolve_local_target(
        self,
        card: LessonCard,
        context: TransferContext | None,
    ) -> TransferContext:
        """Resolve one local write's destination with the registry's shared scope rules."""
        return resolve_transfer_context(
            transfer_context=context,
            task_family=(card.task_family if "task_family" in card.model_fields_set else None),
            domain=card.domain if "domain" in card.model_fields_set else None,
            # source_run_id describes the source card, not a declared target run.
            fallback_run_id=card.source_run_id if context is None else None,
        )

    def _normalized_card_for_write(
        self,
        card: LessonCard,
        target: TransferContext,
    ) -> LessonCard:
        """Use the exact persisted normalization shared by preflight and insertion."""
        return _prepare_lesson_card_for_write(self._normalize_card(card, resolved_context=target))

    def _revalidate_transfer(
        self,
        card: LessonCard,
        query: LessonQuery,
        *,
        target_context: TransferContext,
    ) -> bool:
        if card.task_family != target_context.task_family:
            return False
        return self._matches_query(card, query, include_trust=False)

    def _demoted_entry(
        self,
        entry: LessonIndexEntry,
        *,
        ttl_days: int,
        now: datetime,
    ) -> LessonIndexEntry:
        card = load_lesson_card(self._store, entry.artifact_ref)
        evidence_anchor = self._evidence_anchor(entry, card)
        if evidence_anchor is not None and now - evidence_anchor > timedelta(days=ttl_days):
            return entry.model_copy(update={"trust_level": LessonTrustLevel.LOW_CONFIDENCE})
        return entry

    @staticmethod
    def _activity_anchor(entry: LessonIndexEntry) -> datetime | None:
        """Return the usage clock used only for retention and garbage collection."""
        return timestamps.parse_iso_datetime(
            entry.last_accessed_at
        ) or timestamps.parse_iso_datetime(entry.last_seen)

    @staticmethod
    def _access_path(index_path: Path, lesson_id: str) -> Path:
        """Return the opaque per-lesson path for its retention-only access hint."""
        digest = sha256(lesson_id.encode("utf-8")).hexdigest()
        return index_path.parent / "access" / f"{digest}.txt"

    @classmethod
    def _record_access(cls, entry: LessonIndexEntry, *, index_path: Path, now: datetime) -> None:
        """Persist a daily-throttled retention hint without rewriting evidence indexes."""
        last_accessed_at = entry.last_accessed_at
        if (
            last_accessed_at is None
            or last_accessed_at.tzinfo is None
            or last_accessed_at.utcoffset() is None
            or now - last_accessed_at >= timedelta(days=1)
        ):
            cls._write_bytes(
                now.isoformat().encode("utf-8"),
                path=cls._access_path(index_path, entry.lesson_id),
            )
        entry.last_accessed_at = now

    @staticmethod
    def _evidence_anchor(entry: LessonIndexEntry, card: LessonCard) -> datetime | None:
        """Use the selected transfer or latest local evidence time, never usage time."""
        created_at = timestamps.parse_iso_datetime(card.created_at)
        if card.transfer_chain:
            return created_at
        last_seen = timestamps.parse_iso_datetime(entry.last_seen)
        return (
            max(last_seen, created_at) if last_seen is not None and created_at is not None else None
        )

    def _index_path_for_context(self, context: TransferContext) -> Path:
        return self._root.joinpath(*transfer_scope_path_parts(context), "index.json")

    def _legacy_index_path_for_context(self, context: TransferContext) -> Path:
        return (
            self._root
            / _legacy_tenant_partition(context.tenant_hash)
            / context.task_family_slug
            / context.domain_slug
            / "index.json"
        )

    def _iter_index_paths(self) -> list[tuple[TransferPathBinding, Path]]:
        paths = sorted(self._root.rglob("index.json"))
        result: list[tuple[TransferPathBinding, Path]] = []
        for path in paths:
            result.append(
                (decode_transfer_scope_path(path.relative_to(self._root).parts[:-1]), path)
            )
        return result

    def _persist_index(
        self,
        snapshot: LessonIndexSnapshot,
        *,
        context: TransferContext | None = None,
        path: Path | None = None,
    ) -> None:
        active_context = context or (
            snapshot.source_scope.context()
            if snapshot.source_scope is not None
            else resolve_transfer_context(
                task_family=snapshot.task_family,
                domain=snapshot.domain,
            )
        )
        expected_scope = TransferSourceScope.from_context(active_context)
        if snapshot.source_scope is None and snapshot.entries:
            raise TransferScopeRefusedError(
                [
                    _scope_refusal(
                        path or self._index_path_for_context(active_context),
                        TransferScopeRefusalReason.SOURCE_BINDING_MISSING,
                    )
                ]
            )
        if snapshot.source_scope is not None and snapshot.source_scope != expected_scope:
            reason = (
                TransferScopeRefusalReason.CROSS_TENANT_NOT_AUTHORIZED
                if snapshot.source_scope.tenant_hash != expected_scope.tenant_hash
                else TransferScopeRefusalReason.PATH_BODY_MISMATCH
            )
            raise TransferScopeRefusedError(
                [_scope_refusal(path or self._index_path_for_context(active_context), reason)]
            )
        if snapshot.source_scope is not None and (
            snapshot.task_family != expected_scope.task_family
            or snapshot.domain != expected_scope.domain
        ):
            raise TransferScopeRefusedError(
                [
                    _scope_refusal(
                        path or self._index_path_for_context(active_context),
                        TransferScopeRefusalReason.PATH_BODY_MISMATCH,
                    )
                ]
            )
        snapshot.schema_version = "3.0"
        snapshot.source_scope = expected_scope
        snapshot.snapshot_created_at = datetime.now(UTC)
        snapshot.task_family = snapshot.task_family or active_context.task_family
        snapshot.domain = snapshot.domain or active_context.domain
        if any(
            entry.task_family != expected_scope.task_family
            or entry.domain != expected_scope.domain
            or entry.origin_tenant_hash != expected_scope.tenant_hash
            or entry.origin_tenant_scope_status != expected_scope.tenant_scope_status
            for entry in snapshot.entries
        ):
            raise TransferScopeRefusedError(
                [
                    _scope_refusal(
                        path or self._index_path_for_context(active_context),
                        TransferScopeRefusalReason.ENTRY_SCOPE_MISMATCH,
                    )
                ]
            )
        self._write_index_file(snapshot, path=path or self._index_path_for_context(active_context))
        self._last_snapshot_ref = self._store.put_json(
            snapshot,
            PutOptions(
                kind=_LESSON_INDEX_KIND,
                media_type="application/json",
                schema=_LESSON_INDEX_SCHEMA,
            ),
            # source_scope.tenant_hash is required even for explicit null;
            # omission would make our own unscoped 3.0 snapshot unreadable.
            canon_spec=CanonSpec(forbid_floats=False, exclude_none=False),
        )

    @staticmethod
    def _write_bytes(payload: bytes, *, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="wb",
            delete=False,
            dir=str(path.parent),
            prefix=".lessons.",
            suffix=".tmp",
        ) as tmp:
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp_path = Path(tmp.name)
        os.replace(tmp_path, path)

    @staticmethod
    def _write_index_file(snapshot: LessonIndexSnapshot, *, path: Path) -> None:
        payload = snapshot.model_dump_json(indent=2).encode("utf-8")
        LessonRegistry._write_bytes(payload, path=path)

    def _load_scoped_index(
        self, path_binding: TransferPathBinding, path: Path
    ) -> LessonIndexSnapshot:
        try:
            snapshot = self._load_index_file(path)
        except (ValueError, ValidationError):
            raise TransferScopeRefusedError(
                [_scope_refusal(path, TransferScopeRefusalReason.INVALID_SOURCE_BODY)]
            ) from None
        refusal = transfer_scope_refusal(path_binding, snapshot.source_scope, path)
        if refusal is not None:
            raise TransferScopeRefusedError([refusal])
        scope = snapshot.source_scope
        assert scope is not None
        if snapshot.task_family != scope.task_family or snapshot.domain != scope.domain:
            raise TransferScopeRefusedError(
                [_scope_refusal(path, TransferScopeRefusalReason.PATH_BODY_MISMATCH)]
            )
        if any(
            entry.task_family != scope.task_family
            or entry.domain != scope.domain
            or entry.origin_tenant_hash != scope.tenant_hash
            or entry.origin_tenant_scope_status != scope.tenant_scope_status
            for entry in snapshot.entries
        ):
            raise TransferScopeRefusedError(
                [_scope_refusal(path, TransferScopeRefusalReason.ENTRY_SCOPE_MISMATCH)]
            )
        return snapshot

    @classmethod
    def _load_index_file(cls, path: Path) -> LessonIndexSnapshot:
        snapshot = LessonIndexSnapshot.model_validate_json(path.read_text(encoding="utf-8"))
        for entry in snapshot.entries:
            try:
                accessed_at = datetime.fromisoformat(
                    cls._access_path(path, entry.lesson_id).read_text(encoding="utf-8")
                )
            except (OSError, ValueError):
                continue
            if accessed_at.tzinfo is None or accessed_at.utcoffset() is None:
                continue
            persisted_access = entry.last_accessed_at
            if (
                persisted_access is None
                or persisted_access.tzinfo is None
                or persisted_access.utcoffset() is None
            ):
                entry.last_accessed_at = accessed_at
            else:
                entry.last_accessed_at = max(persisted_access, accessed_at)
        return snapshot

    @classmethod
    def load_snapshot(
        cls,
        store: FileSystemCAS,
        ref: ArtifactRef | str,
    ) -> LessonIndexSnapshot:
        snapshot = cast(
            "LessonIndexSnapshot",
            _load_profiled_search_artifact(
                store,
                ref,
                kind=_LESSON_INDEX_KIND,
                schema_name=_LESSON_INDEX_SCHEMA.name,
                supported_versions=frozenset({"1.0", "3.0"}),
                model_type=LessonIndexSnapshot,
            ),
        )
        cls._bound_snapshot_scope(snapshot, Path(str(ref)))
        return snapshot

    @staticmethod
    def _bound_snapshot_scope(snapshot: LessonIndexSnapshot, locator: Path) -> TransferSourceScope:
        scope = snapshot.source_scope
        if scope is None:
            raise TransferScopeRefusedError(
                [_scope_refusal(locator, TransferScopeRefusalReason.SOURCE_BINDING_MISSING)]
            )
        if snapshot.task_family != scope.task_family or snapshot.domain != scope.domain:
            raise TransferScopeRefusedError(
                [_scope_refusal(locator, TransferScopeRefusalReason.PATH_BODY_MISMATCH)]
            )
        if any(
            entry.task_family != scope.task_family
            or entry.domain != scope.domain
            or entry.origin_tenant_hash != scope.tenant_hash
            or entry.origin_tenant_scope_status != scope.tenant_scope_status
            for entry in snapshot.entries
        ):
            raise TransferScopeRefusedError(
                [_scope_refusal(locator, TransferScopeRefusalReason.ENTRY_SCOPE_MISMATCH)]
            )
        return scope

    @staticmethod
    def _entry_priority(entry: LessonIndexEntry) -> tuple[bool, float, int, float]:
        last_seen = timestamps.parse_iso_datetime(entry.last_seen)
        return (
            entry.invalidated,
            -entry.provenance_weight,
            -entry.occurrence_count,
            -last_seen.timestamp() if last_seen is not None else math.inf,
        )

    def _sorted_entries(self, snapshot: LessonIndexSnapshot) -> list[LessonIndexEntry]:
        return sorted(snapshot.entries, key=self._entry_priority)


__all__ = [
    "LessonCard",
    "LessonIndexEntry",
    "LessonIndexSnapshot",
    "LessonKind",
    "LessonPattern",
    "LessonQuery",
    "LessonRegistry",
    "LessonTrustLevel",
    "LessonTransferBundle",
    "lesson_from_failure_card",
    "load_lesson_card",
    "persist_lesson_card",
    "success_lesson_from_outcome",
]
