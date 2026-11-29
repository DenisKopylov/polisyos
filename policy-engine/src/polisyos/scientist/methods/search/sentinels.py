"""Sentinel candidates and deterministic injection protocol."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts.manifest import ArtifactRef, InputRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec

if TYPE_CHECKING:
    from collections.abc import Iterator

SENTINEL_METADATA_KEY = "__sentinel__"
_SENTINEL_SET_KIND = "scientist.search.sentinel_set"
_SENTINEL_SET_SCHEMA = SchemaInfo(
    name="polisyos.scientist.search.SentinelSet",
    version="1.0",
)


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

    def inject_batch(self, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [candidate for candidate, _ in self._inject_batch_with_roles(candidates)]

    def _inject_batch_with_roles(
        self, candidates: list[dict[str, Any]]
    ) -> Iterator[tuple[dict[str, Any], bool]]:
        if not self._sentinel_set.sentinels:
            yield from ((candidate, False) for candidate in candidates)
            return
        for candidate in candidates:
            yield candidate, False
            self._regulars_since_last += 1
            if self._regulars_since_last >= self._sentinel_set.injection_rate:
                yield self._decorated_sentinel(self._next_sentinel()), True
                self._regulars_since_last = 0

    def wrap_candidate_generator(self, generator: Any) -> Any:
        return _SentinelWrappedGenerator(self, generator)

    def wrap_batch_generator(self, generator: Any) -> Any:
        return self.wrap_candidate_generator(generator)

    def _next_sentinel(self) -> SentinelCandidate:
        sentinels = self._sentinel_set.sentinels
        sentinel = sentinels[self._cursor % len(sentinels)]
        self._cursor += 1
        return sentinel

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

    def generate(
        self, history: list[Any], current_best: dict[str, Any] | None, context: dict[str, Any]
    ) -> dict[str, Any]:
        injector = self._injector
        is_sentinel = bool(injector._sentinel_due and injector._sentinel_set.sentinels)
        if is_sentinel:
            injector._sentinel_due = False
            candidate = injector._decorated_sentinel(injector._next_sentinel())
        else:
            candidate = self._generator.generate(history, current_best, context)
            injector._regulars_since_last += 1
            if injector._regulars_since_last >= injector._sentinel_set.injection_rate:
                injector._regulars_since_last = 0
                injector._sentinel_due = True
        dispatch = _ACTIVE_SENTINEL_DISPATCH.get()
        if dispatch is not None and dispatch.generator is self:
            dispatch.record([(candidate, is_sentinel)])
        return candidate

    def generate_batch(
        self,
        history: list[Any],
        current_best: dict[str, Any] | None,
        context: dict[str, Any],
        batch_size: int,
    ) -> list[dict[str, Any]]:
        generator = self._generator
        generate_batch = getattr(generator, "generate_batch", None)
        if callable(generate_batch):
            batch = generate_batch(history, current_best, context, batch_size)
        else:
            batch = [generator.generate(history, current_best, context) for _ in range(batch_size)]
        dispatch = _ACTIVE_SENTINEL_DISPATCH.get()
        if dispatch is None or dispatch.generator is not self:
            return self._injector.inject_batch(batch)
        issued = list(self._injector._inject_batch_with_roles(batch))
        dispatch.record(issued)
        return [candidate for candidate, _ in issued]


def _dispatch_candidate_key(candidate: dict[str, Any]) -> bytes:
    canonical = json.dumps(candidate, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).digest()


class _SentinelDispatch:
    """Bind the runner's control admission to actual injector occurrences in order."""

    def __init__(self, generator: _SentinelWrappedGenerator) -> None:
        self.generator = generator
        self._pending: deque[tuple[bytes, bool]] = deque()

    def record(self, candidates: list[tuple[dict[str, Any], bool]]) -> None:
        self._pending = deque(
            (_dispatch_candidate_key(candidate), is_sentinel)
            for candidate, is_sentinel in candidates
        )

    def consume(self, candidate: dict[str, Any]) -> bool:
        if not self._pending:
            return False
        expected, is_sentinel = self._pending.popleft()
        if _dispatch_candidate_key(candidate) != expected:
            raise ValueError("search_sentinel_dispatch_mismatch")
        return is_sentinel


_ACTIVE_SENTINEL_DISPATCH: ContextVar[_SentinelDispatch | None] = ContextVar(
    "_ACTIVE_SENTINEL_DISPATCH", default=None
)


@contextmanager
def _capture_sentinel_dispatch(generator: Any) -> Iterator[_SentinelDispatch | None]:
    """Open one ephemeral authorization stream for an exact stock injector wrapper."""
    if (
        type(generator) is not _SentinelWrappedGenerator
        or type(generator._injector) is not SentinelInjector
    ):
        yield None
        return
    dispatch = _SentinelDispatch(generator)
    token = _ACTIVE_SENTINEL_DISPATCH.set(dispatch)
    try:
        yield dispatch
    finally:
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
