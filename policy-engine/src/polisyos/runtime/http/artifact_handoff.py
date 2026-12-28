"""Synchronize guarded owner callbacks with actual ASGI handoff."""

from __future__ import annotations

import hashlib
import json
import math
import threading
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

from anyio import fail_after, from_thread

from polisyos.core.artifacts import (
    ArtifactRef,
    CoreJsonReadLimits,
    SchemaInfo,
    SegmentedArtifactProfile,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from anyio.lowlevel import EventLoopToken
    from starlette.requests import Request
    from starlette.types import Message, Send

    from polisyos.scientist.evidence.claims import ClaimLedgerOwnerKey
    from polisyos.scientist.publishing import OutputAudience


DECISION_SEGMENT_ROOT_SCHEMA = "polisyos.core.segmented_artifact.root"
DECISION_GRADE_ROOT_KIND = "scientist.decision_grade_export"
DECISION_GRADE_INTERNAL_KINDS = frozenset(
    {
        "scientist.decision_grade_export.segment",
        "scientist.decision_grade_export.segment_index",
    }
)
DECISION_GRADE_PROTECTED_KINDS = DECISION_GRADE_INTERNAL_KINDS | {DECISION_GRADE_ROOT_KIND}
ARTIFACT_CENSUS_STATE = "artifact_profile_census_handoff"


@dataclass(frozen=True, slots=True)
class ArtifactCensusSelection:
    """Bind a response to one exact selected artifact and its store owner."""

    store: object
    ref: ArtifactRef


@dataclass(frozen=True, slots=True)
class DecisionGradeSegmentBinding:
    """Server-selected admission inputs independent of the supplied segment root."""

    ref: ArtifactRef
    owner_key: ClaimLedgerOwnerKey
    packet_ref: ArtifactRef
    audience: OutputAudience
    segmented_profile: SegmentedArtifactProfile
    read_limits: CoreJsonReadLimits


def index_decision_segment_bindings(
    selections: tuple[DecisionGradeSegmentBinding, ...],
) -> Mapping[tuple[str, str], DecisionGradeSegmentBinding]:
    """Index unambiguous deployment selections independent of the root payload."""
    if type(selections) is not tuple:
        raise ValueError("decision_grade_segment_selections_invalid")
    bindings: dict[tuple[str, str], DecisionGradeSegmentBinding] = {}
    if not selections:
        return MappingProxyType(bindings)

    from polisyos.scientist.evidence.claims import ClaimLedgerOwnerKey
    from polisyos.scientist.publishing import OutputAudience

    for selected in selections:
        if (
            type(selected) is not DecisionGradeSegmentBinding
            or type(selected.ref) is not ArtifactRef
            or selected.ref.kind != DECISION_GRADE_ROOT_KIND
            or selected.ref.manifest_profile_sha256 is None
            or type(selected.owner_key) is not ClaimLedgerOwnerKey
            or type(selected.packet_ref) is not ArtifactRef
            or selected.packet_ref.manifest_profile_sha256 is None
            or type(selected.audience) is not OutputAudience
            or type(selected.segmented_profile) is not SegmentedArtifactProfile
            or type(selected.read_limits) is not CoreJsonReadLimits
        ):
            raise ValueError("decision_grade_segment_selection_invalid")
        key = (str(selected.ref.artifact_id), selected.ref.manifest_profile_sha256)
        if key in bindings:
            raise ValueError("decision_grade_segment_selection_ambiguous")
        bindings[key] = selected
    return MappingProxyType(bindings)


@dataclass(frozen=True, slots=True)
class DecisionGradeCensusSelection(ArtifactCensusSelection):
    """Bind one output to its current Claim owner and exact response bytes."""

    claim_owner: object
    owner_key: object
    audience: object
    packet_ref: ArtifactRef
    schema: SchemaInfo
    export_digest: str
    body_digest: str
    segmented_profile: SegmentedArtifactProfile | None = None
    read_limits: CoreJsonReadLimits | None = None
    verify_projection: Callable[[object, object, object], Awaitable[None]] | None = None


def mark_artifact_census(request: Request, *, store: object, ref: ArtifactRef) -> None:
    """Register the subject that must be recensused at network handoff."""
    if type(ref) is not ArtifactRef or ref.manifest_profile_sha256 is None:
        raise ArtifactHandoffClosedError("artifact_handoff_exact_ref_required")
    if getattr(request.state, ARTIFACT_CENSUS_STATE, None) is not None:
        raise ArtifactHandoffClosedError("artifact_handoff_selection_ambiguous")
    setattr(request.state, ARTIFACT_CENSUS_STATE, ArtifactCensusSelection(store=store, ref=ref))


def mark_decision_grade_census(
    request: Request,
    *,
    claim_owner: object,
    owner_key: object,
    audience: object,
    packet_ref: ArtifactRef,
    schema: SchemaInfo | None,
    export_digest: str,
    body_digest: str,
    segmented_profile: SegmentedArtifactProfile | None = None,
    read_limits: CoreJsonReadLimits | None = None,
    verify_projection: Callable[[object, object, object], Awaitable[None]] | None = None,
) -> None:
    """Narrow an existing exact selection to its verified decision-grade owner."""
    selected = getattr(request.state, ARTIFACT_CENSUS_STATE, None)
    if (
        type(selected) is not ArtifactCensusSelection
        or selected.ref.kind != DECISION_GRADE_ROOT_KIND
        or type(packet_ref) is not ArtifactRef
        or packet_ref.manifest_profile_sha256 is None
        or type(schema) is not SchemaInfo
        or (schema.name == DECISION_SEGMENT_ROOT_SCHEMA) != (segmented_profile is not None)
        or (read_limits is not None and type(read_limits) is not CoreJsonReadLimits)
        or (
            segmented_profile is not None
            and (
                type(segmented_profile) is not SegmentedArtifactProfile
                or read_limits is None
                or schema.version != "1"
            )
        )
        or type(export_digest) is not str
        or len(export_digest) != 64
        or type(body_digest) is not str
        or len(body_digest) != 64
    ):
        raise ArtifactHandoffClosedError("decision_grade_handoff_binding_invalid")
    setattr(
        request.state,
        ARTIFACT_CENSUS_STATE,
        DecisionGradeCensusSelection(
            store=selected.store,
            ref=selected.ref,
            claim_owner=claim_owner,
            owner_key=owner_key,
            audience=audience,
            packet_ref=packet_ref,
            schema=schema,
            export_digest=export_digest,
            body_digest=body_digest,
            segmented_profile=segmented_profile,
            read_limits=read_limits,
            verify_projection=verify_projection,
        ),
    )


def decision_grade_export_digest(export: object) -> str:
    """Bind producer and consumer to the same complete validated export value."""
    dump = getattr(export, "model_dump", None)
    if not callable(dump):
        raise ValueError("decision_grade_export_unavailable")
    encoded = json.dumps(
        dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class ArtifactHandoffClosedError(RuntimeError):
    """A timed-out or cancelled owner callback may no longer hand off bytes."""


@dataclass(frozen=True, slots=True)
class ArtifactHandoffObservation:
    """Record what the local ASGI transport accepted, not recipient delivery."""

    headers_attempted: bool
    headers_handed_off: bool
    body_attempted: bool
    body_bytes_handed_off: int


class ArtifactHandoff:
    """Hold a cancellation barrier until each in-flight ASGI send settles.

    A synchronous owner callback invokes ``send`` while its leases remain
    held. If a dependency timeout wins before that callback reaches ``send``,
    ``abort`` prevents any later handoff. If a send has already started,
    ``abort`` waits for it to settle so an error response cannot race it.
    """

    def __init__(self, send: Send, *, token: EventLoopToken, timeout_seconds: float) -> None:
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("artifact handoff timeout must be finite and positive")
        self._send = send
        self._token = token
        self._timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._stop = threading.Event()
        self._headers_attempted = False
        self._headers_handed_off = False
        self._body_attempted = False
        self._body_bytes_handed_off = 0

    def stop_requested(self) -> bool:
        """Give a bounded owner scan a nonblocking cancellation probe."""
        return self._stop.is_set()

    def require_open(self) -> None:
        """Raise before or during an owner scan after its caller has stopped."""
        if self._stop.is_set():
            raise ArtifactHandoffClosedError("artifact_handoff_cancelled")

    async def _send_with_deadline(
        self,
        message: Message,
        check_live: Callable[[], float] | None,
        checkpoint: Callable[[], Awaitable[float]] | None,
    ) -> None:
        timeout = self._timeout_seconds
        if checkpoint is not None:
            remaining = await checkpoint()
            if not math.isfinite(remaining) or remaining <= 0:
                raise TimeoutError("artifact_handoff_deadline_elapsed")
            timeout = min(timeout, remaining)
        if check_live is not None:
            remaining = check_live()
            if not math.isfinite(remaining) or remaining <= 0:
                raise TimeoutError("artifact_handoff_deadline_elapsed")
            timeout = min(timeout, remaining)
        # Linearize cancellation and actual send start. If cancellation wins,
        # no new send begins; otherwise abort waits until this send settles.
        with self._state_lock:
            self.require_open()
            if message["type"] == "http.response.start":
                self._headers_attempted = True
            else:
                self._body_attempted = True
        with fail_after(timeout):
            await self._send(message)

    def send(
        self,
        message: Message,
        *,
        check_live: Callable[[], float] | None = None,
        checkpoint: Callable[[], Awaitable[float]] | None = None,
    ) -> None:
        """Send from the owner worker and wait until the event loop settles it."""
        with self._lock:
            self.require_open()
            if check_live is not None:
                check_live()
            message_type = message.get("type")
            if message_type == "http.response.start":
                if self._headers_attempted:
                    raise ArtifactHandoffClosedError("artifact_handoff_duplicate_headers")
            elif message_type == "http.response.body":
                body = message.get("body", b"")
                if not self._headers_handed_off or type(body) is not bytes:
                    raise ArtifactHandoffClosedError("artifact_handoff_invalid_body")
            else:
                raise ArtifactHandoffClosedError("artifact_handoff_invalid_message")
            from_thread.run(
                self._send_with_deadline, message, check_live, checkpoint, token=self._token
            )
            if message_type == "http.response.start":
                self._headers_handed_off = True
            elif message_type == "http.response.body":
                self._body_bytes_handed_off += len(message.get("body", b""))

    def abort(self) -> ArtifactHandoffObservation:
        """Stop pending callbacks and wait for any started handoff to settle."""
        with self._state_lock:
            self._stop.set()
        with self._lock:
            return self._observation()

    def observation(self) -> ArtifactHandoffObservation:
        """Return a synchronized local handoff observation."""
        with self._lock:
            return self._observation()

    def _observation(self) -> ArtifactHandoffObservation:
        return ArtifactHandoffObservation(
            headers_attempted=self._headers_attempted,
            headers_handed_off=self._headers_handed_off,
            body_attempted=self._body_attempted,
            body_bytes_handed_off=self._body_bytes_handed_off,
        )
