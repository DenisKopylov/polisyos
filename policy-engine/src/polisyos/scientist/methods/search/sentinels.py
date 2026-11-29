"""Sentinel candidates and deterministic injection protocol."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from enum import Enum
from threading import RLock
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts.manifest import ArtifactRef, InputRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec, fingerprint
from polisyos.scientist.methods.search.contracts import GenerationNotice, GenerationTransition

if TYPE_CHECKING:
    from collections.abc import Iterator

SENTINEL_METADATA_KEY = "__sentinel__"
_SENTINEL_SET_KIND = "scientist.search.sentinel_set"
_SENTINEL_SET_SCHEMA = SchemaInfo(
    name="polisyos.scientist.search.SentinelSet",
    version="1.0",
)
_SENTINEL_CADENCE_CANON = CanonSpec(forbid_floats=False, exclude_none=False)


def _stable_candidate_hash(candidate: dict[str, Any]) -> str:
    payload = {key: value for key, value in candidate.items() if not str(key).startswith("__")}
    material = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


class SentinelKind(str, Enum):
    """Sentinel kind public type."""

    CALIBRATION = "calibration"
    REGRESSION = "regression"


class SentinelCandidate(BaseModel):
    """Known-good sentinel candidate used for calibration health checks."""

    model_config = ConfigDict(extra="forbid")

    sentinel_id: str = Field(min_length=1)
    kind: SentinelKind
    candidate: dict[str, Any] = Field(default_factory=dict)
    candidate_hash: str | None = None
    expected_stage_a_pass: bool = True
    expected_stage_b_approve: bool = True
    expected_min_level: int = Field(default=2, ge=0)
    source_candidate_ref: ArtifactRef | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _fill_candidate_hash(self) -> SentinelCandidate:
        if not self.candidate_hash:
            self.candidate_hash = _stable_candidate_hash(self.candidate)
        return self


class SentinelSet(BaseModel):
    """Set of sentinels with deterministic injection policy."""

    model_config = ConfigDict(extra="forbid")

    set_id: str = Field(min_length=1)
    schema_version: str = Field(default="1.0", pattern=r"^\d+\.\d+$")
    suite_id: str = Field(min_length=1)
    suite_version: str = Field(default="1.0", pattern=r"^\d+\.\d+$")
    sentinels: list[SentinelCandidate] = Field(default_factory=list)
    injection_rate: int = Field(default=20, ge=1)
    pass_rate_floor: float = Field(default=0.9, ge=0.0, le=1.0)


class SentinelObservation(BaseModel):
    """Recorded sentinel pass/fail observation."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(default="1.0", pattern=r"^\d+\.\d+$")
    sentinel_id: str = Field(min_length=1)
    kind: SentinelKind
    candidate_hash: str = Field(min_length=1)
    final_action: str = Field(min_length=1)
    level_reached: int = Field(ge=0)
    stage_a_passed: bool | None = None
    stage_b_approved: bool | None = None
    observed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    metadata: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_outcome(
        cls,
        sentinel: SentinelCandidate,
        outcome: Any,
    ) -> SentinelObservation:
        stage_results = getattr(outcome, "stage_results", {}) or {}
        sorted_levels = sorted(stage_results)
        level_reached = sorted_levels[-1] if sorted_levels else 0
        stage_a_result = stage_results.get(2) or stage_results.get(1) or stage_results.get(0)
        stage_b_result = None
        for level in sorted_levels:
            if level >= 4:
                stage_b_result = stage_results[level]
                break
        return cls(
            sentinel_id=sentinel.sentinel_id,
            kind=sentinel.kind,
            candidate_hash=sentinel.candidate_hash or "",
            final_action=str(getattr(outcome, "final_action", "unknown")),
            level_reached=level_reached,
            stage_a_passed=(
                None
                if stage_a_result is None
                else bool(getattr(stage_a_result, "is_promising", False))
            ),
            stage_b_approved=(
                None
                if stage_b_result is None
                else bool(getattr(stage_b_result, "is_promising", False))
            ),
            metadata={"ticket_id": getattr(outcome, "ticket_id", None)},
        )


def extract_sentinel_metadata(candidate: dict[str, Any]) -> dict[str, Any] | None:
    """Return sentinel-only metadata attached to a candidate without mutating the candidate."""
    raw = candidate.get(SENTINEL_METADATA_KEY)
    return raw if isinstance(raw, dict) else None


def strip_internal_candidate_metadata(candidate: dict[str, Any]) -> dict[str, Any]:
    """Remove sentinel-private metadata before a candidate leaves internal search infrastructure."""
    return {key: value for key, value in candidate.items() if not str(key).startswith("__")}


def persist_sentinel_set(
    store: FileSystemCAS,
    sentinel_set: SentinelSet,
    *,
    inputs: list[InputRef] | None = None,
) -> ArtifactRef:
    """Persist the sentinel set used to probe regressions and hidden-holdout behavior."""
    return store.put_json(
        sentinel_set,
        PutOptions(
            kind=_SENTINEL_SET_KIND,
            media_type="application/json",
            schema=_SENTINEL_SET_SCHEMA,
            inputs=list(inputs or []),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )


def load_sentinel_set(store: FileSystemCAS, ref: ArtifactRef | str) -> SentinelSet:
    """Load sentinel set."""
    from polisyos.core.artifacts import load_core_json_artifact

    return SentinelSet.model_validate(load_core_json_artifact(store, ref))


class SentinelInjector:
    """Wrapper-based deterministic sentinel injection."""

    def __init__(self, sentinel_set: SentinelSet):
        self._sentinel_set = sentinel_set
        self._cursor = 0
        self._regulars_since_last = 0
        self._sentinel_due = False
        self._dispatch_lock = RLock()
        self._dispatch: _SentinelDispatch | None = None

    def inject_batch(self, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        with self._cadence_access():
            if self._dispatch is not None:
                raise ValueError("search_sentinel_dispatch_owner_active")
            return [candidate for candidate, _ in self._inject_batch_with_roles(candidates)]

    @contextmanager
    def _cadence_access(self) -> Iterator[None]:
        if not self._dispatch_lock.acquire(blocking=False):
            raise ValueError("search_sentinel_dispatch_owner_active")
        try:
            yield
        finally:
            self._dispatch_lock.release()

    def _inject_batch_with_roles(
        self, candidates: list[dict[str, Any]]
    ) -> Iterator[tuple[dict[str, Any], bool]]:
        if not self._sentinel_set.sentinels:
            yield from ((candidate, False) for candidate in candidates)
            return
        for candidate in candidates:
            yield candidate, False
            if self._advance_regular(candidate):
                yield self._decorated_sentinel(self._next_sentinel()), True

    def wrap_candidate_generator(self, generator: Any) -> Any:
        return _SentinelWrappedGenerator(self, generator)

    def wrap_batch_generator(self, generator: Any) -> Any:
        return self.wrap_candidate_generator(generator)

    def _next_sentinel(self) -> SentinelCandidate:
        sentinels = self._sentinel_set.sentinels
        sentinel = sentinels[self._cursor % len(sentinels)]
        self._cursor += 1
        return sentinel

    def _advance_regular(self, candidate: dict[str, Any]) -> bool:
        if not candidate or not self._sentinel_set.sentinels:
            return False
        self._regulars_since_last += 1
        if self._regulars_since_last < self._sentinel_set.injection_rate:
            return False
        self._regulars_since_last = 0
        return True

    def _decorated_sentinel(self, sentinel: SentinelCandidate) -> dict[str, Any]:
        candidate = {
            key: value for key, value in sentinel.candidate.items() if key != SENTINEL_METADATA_KEY
        }
        candidate[SENTINEL_METADATA_KEY] = {
            **sentinel.metadata,
            "sentinel_id": sentinel.sentinel_id,
            "sentinel_kind": sentinel.kind.value,
            "candidate_hash": sentinel.candidate_hash,
            "expected_stage_a_pass": sentinel.expected_stage_a_pass,
            "expected_stage_b_approve": sentinel.expected_stage_b_approve,
            "expected_min_level": sentinel.expected_min_level,
        }
        return candidate


class _SentinelWrappedGenerator:
    def __init__(self, injector: SentinelInjector, generator: Any) -> None:
        self._injector = injector
        self._generator = generator

    def set_search_run_context(self, context: dict[str, Any]) -> None:
        configure = getattr(self._generator, "set_search_run_context", None)
        if callable(configure):
            configure(context)

    def warm_start_for_context(self, evaluations: list[Any], *, context: dict[str, Any]) -> None:
        contextual = getattr(self._generator, "warm_start_for_context", None)
        if callable(contextual):
            contextual(evaluations, context=context)
            return
        warm_start = getattr(self._generator, "warm_start", None)
        if not callable(warm_start):
            raise TypeError("candidate generator does not accept warm-start evaluations")
        warm_start(evaluations)

    def generate(
        self, history: list[Any], current_best: dict[str, Any] | None, context: dict[str, Any]
    ) -> dict[str, Any]:
        injector = self._injector
        with injector._cadence_access():
            dispatch = _active_sentinel_dispatch(self)
            if dispatch is not None and dispatch.single_source_call and not dispatch.idle:
                raise ValueError("search_sentinel_dispatch_not_consumed")
            is_sentinel = bool(injector._sentinel_due and injector._sentinel_set.sentinels)
            if is_sentinel:
                injector._sentinel_due = False
                candidate = injector._decorated_sentinel(injector._next_sentinel())
            else:
                try:
                    candidate = self._generator.generate(history, current_best, context)
                except GenerationNotice as notice:
                    self._record_notice(notice, limit=1)
                    raise
                if injector._advance_regular(candidate):
                    injector._sentinel_due = True
            if dispatch is not None and (candidate or is_sentinel):
                dispatch.record([(candidate, is_sentinel)])
            return candidate

    def generate_batch(
        self,
        history: list[Any],
        current_best: dict[str, Any] | None,
        context: dict[str, Any],
        batch_size: int,
    ) -> list[dict[str, Any]]:
        injector = self._injector
        with injector._cadence_access():
            dispatch = _active_sentinel_dispatch(self)
            if dispatch is not None and dispatch.single_source_call:
                candidate = self.generate(history, current_best, context)
                return [candidate] if candidate or not dispatch.idle else []
            generator = self._generator
            generate_batch = getattr(generator, "generate_batch", None)
            batch: list[dict[str, Any]] = []
            try:
                if callable(generate_batch):
                    batch = generate_batch(history, current_best, context, batch_size)
                else:
                    for _ in range(batch_size):
                        batch.append(generator.generate(history, current_best, context))
            except GenerationNotice as notice:
                if batch and notice.transition in (
                    GenerationTransition.EXHAUSTED,
                    GenerationTransition.ATTEMPT_LIMIT,
                ):
                    prefixed = GenerationNotice(
                        notice.transition, notice.reason, candidates=(*batch, *notice.candidates)
                    )
                    self._record_notice(prefixed, limit=batch_size)
                    raise prefixed from notice
                self._record_notice(notice, limit=batch_size)
                raise
            issued = list(injector._inject_batch_with_roles(batch))
            if dispatch is not None:
                dispatch.record(issued)
            return [candidate for candidate, _ in issued]

    def _record_notice(self, notice: GenerationNotice, *, limit: int) -> None:
        # The native driver adjudicates the transition and caps the partial
        # batch. A notice carries ordinary producer rows only.
        if len(notice.candidates) > limit:
            return
        candidates: list[dict[str, Any]] = []
        for candidate in notice.candidates:
            if not isinstance(candidate, dict):
                return
            candidates.append(candidate)
        dispatch = _active_sentinel_dispatch(self)
        if dispatch is not None:
            dispatch.record([(candidate, False) for candidate in candidates])
        for candidate in candidates:
            if self._injector._advance_regular(candidate):
                self._injector._sentinel_due = True


def _dispatch_candidate_key(candidate: dict[str, Any]) -> bytes:
    canonical = json.dumps(candidate, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).digest()


class _SentinelDispatch:
    """Bind the runner's control admission to actual injector occurrences in order."""

    def __init__(self, generator: _SentinelWrappedGenerator, *, single_source_call: bool) -> None:
        self.generator = generator
        self.single_source_call = single_source_call
        self._open = True
        self._pending: deque[tuple[bytes, bool]] = deque()

    @property
    def idle(self) -> bool:
        return not self._pending

    def record(self, candidates: list[tuple[dict[str, Any], bool]]) -> None:
        self._pending = deque(
            (_dispatch_candidate_key(candidate), is_sentinel)
            for candidate, is_sentinel in candidates
        )

    def consume(self, candidate: dict[str, Any]) -> bool:
        with self.generator._injector._cadence_access():
            if not self._open or _active_sentinel_dispatch(self.generator) is not self:
                raise ValueError("search_sentinel_dispatch_scope_closed")
            if not self._pending:
                return False
            expected, is_sentinel = self._pending[0]
            if _dispatch_candidate_key(candidate) != expected:
                raise ValueError("search_sentinel_dispatch_mismatch")
            self._pending.popleft()
            return is_sentinel

    def close(self) -> None:
        self._open = False
        self._pending.clear()


_ACTIVE_SENTINEL_DISPATCH: ContextVar[_SentinelDispatch | None] = ContextVar(
    "_ACTIVE_SENTINEL_DISPATCH", default=None
)


def _active_sentinel_dispatch(generator: _SentinelWrappedGenerator) -> _SentinelDispatch | None:
    dispatch = _ACTIVE_SENTINEL_DISPATCH.get()
    owner = generator._injector._dispatch
    if dispatch is not None and dispatch.generator is generator:
        if dispatch is not owner:
            raise ValueError("search_sentinel_dispatch_scope_closed")
        return dispatch
    if owner is not None:
        raise ValueError("search_sentinel_dispatch_owner_active")
    return None


def _sentinel_wrapped_source(generator: Any) -> Any | None:
    """Return the direct source only for a stock wrapper and issuer."""
    if (
        type(generator) is _SentinelWrappedGenerator
        and type(generator._injector) is SentinelInjector
        and not isinstance(generator._generator, _SentinelWrappedGenerator)
    ):
        return generator._generator
    return None


class _SentinelCadenceState(BaseModel):
    """Portable cadence at an idle sequential sentinel dispatch boundary."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    set_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    cursor: int = Field(ge=0)
    regulars_since_last: int = Field(ge=0)
    sentinel_due: bool


def _sentinel_cadence_state(generator: Any) -> _SentinelCadenceState:
    """Read stock cadence only after the last issued occurrence was consumed."""
    if _sentinel_wrapped_source(generator) is None:
        raise ValueError("search_sentinel_checkpoint_dispatch_not_idle")
    injector = generator._injector
    with injector._cadence_access():
        dispatch = _active_sentinel_dispatch(generator)
        if dispatch is None or not dispatch.single_source_call or not dispatch.idle:
            raise ValueError("search_sentinel_checkpoint_dispatch_not_idle")
        return _SentinelCadenceState(
            set_fingerprint=fingerprint(injector._sentinel_set, canon_spec=_SENTINEL_CADENCE_CANON),
            cursor=injector._cursor,
            regulars_since_last=injector._regulars_since_last,
            sentinel_due=injector._sentinel_due,
        )


def _restore_sentinel_cadence(generator: Any, state: _SentinelCadenceState) -> None:
    """Restore verified cadence into the same pristine sentinel configuration."""
    current = _sentinel_cadence_state(generator)
    if current.cursor or current.regulars_since_last or current.sentinel_due:
        raise ValueError("search_sentinel_checkpoint_target_not_pristine")
    if type(state) is not _SentinelCadenceState or state.set_fingerprint != current.set_fingerprint:
        raise ValueError("search_sentinel_checkpoint_set_mismatch")
    injector = generator._injector
    sentinel_set = injector._sentinel_set
    if (
        state.regulars_since_last >= sentinel_set.injection_rate
        or (state.sentinel_due and state.regulars_since_last != 0)
        or (
            not sentinel_set.sentinels
            and (state.cursor or state.regulars_since_last or state.sentinel_due)
        )
    ):
        raise ValueError("search_sentinel_checkpoint_cadence_invalid")
    injector._cursor = state.cursor
    injector._regulars_since_last = state.regulars_since_last
    injector._sentinel_due = state.sentinel_due


@contextmanager
def _capture_sentinel_dispatch(
    generator: Any, *, single_source_call: bool = False
) -> Iterator[_SentinelDispatch | None]:
    """Open one ephemeral authorization stream for an exact stock injector wrapper."""
    if (
        type(generator) is not _SentinelWrappedGenerator
        or type(generator._injector) is not SentinelInjector
    ):
        yield None
        return
    if single_source_call and _sentinel_wrapped_source(generator) is None:
        raise ValueError("search_sentinel_single_source_required")
    dispatch = _SentinelDispatch(generator, single_source_call=single_source_call)
    injector = generator._injector
    with injector._cadence_access():
        if injector._dispatch is not None:
            raise ValueError("search_sentinel_dispatch_owner_active")
        token = _ACTIVE_SENTINEL_DISPATCH.set(dispatch)
        injector._dispatch = dispatch
        try:
            yield dispatch
        finally:
            dispatch.close()
            injector._dispatch = None
            _ACTIVE_SENTINEL_DISPATCH.reset(token)


__all__ = [
    "SENTINEL_METADATA_KEY",
    "SentinelCandidate",
    "SentinelInjector",
    "SentinelKind",
    "SentinelObservation",
    "SentinelSet",
    "extract_sentinel_metadata",
    "load_sentinel_set",
    "persist_sentinel_set",
    "strip_internal_candidate_metadata",
]
