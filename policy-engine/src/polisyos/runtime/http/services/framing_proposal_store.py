"""Durable compare-and-set contract for candidate problem-framing proposals."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from polisyos.core.artifacts import ArtifactRef

if TYPE_CHECKING:
    from datetime import datetime

FramingProposalAdmissionStatus = Literal["lease_acquired", "replay", "conflict", "blocked"]


def _selected_ref(value: ArtifactRef) -> bool:
    """Require the complete artifact locator selected by a framing readback."""
    return (
        type(value) is ArtifactRef
        and value.manifest_profile_sha256 is not None
        and len(value.manifest_profile_sha256) == 71
        and value.manifest_profile_sha256.startswith("sha256:")
        and all(character in "0123456789abcdef" for character in value.manifest_profile_sha256[7:])
    )


@dataclass(frozen=True, slots=True)
class FramingProposalHeadRecord:
    """Current authoritative candidate-framing proposal for one exact owner scope."""

    tenant_id: str
    cell_id: str
    actor_subject: str
    case_id: str
    revision: int
    proposal_ref: ArtifactRef
    updated_at: datetime

    def __post_init__(self) -> None:
        if self.revision < 1 or not _selected_ref(self.proposal_ref):
            raise ValueError("framing_proposal_head_is_not_selected")
        if self.updated_at.tzinfo is None or self.updated_at.utcoffset() is None:
            raise ValueError("framing_proposal_head_time_must_be_aware")


@dataclass(frozen=True, slots=True)
class FramingProposalAdmission:
    """Result of one idempotent reservation attempt before compiler work begins."""

    status: FramingProposalAdmissionStatus
    reservation_id: str | None = None
    lease_token: str | None = None
    lease_expires_at: datetime | None = None
    proposal_ref: ArtifactRef | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.status == "lease_acquired":
            if (
                not self.reservation_id
                or not self.lease_token
                or self.lease_expires_at is None
                or self.proposal_ref is not None
                or self.reason is not None
            ):
                raise ValueError("framing_proposal_lease_admission_malformed")
        elif self.status == "replay":
            if (
                self.proposal_ref is None
                or not _selected_ref(self.proposal_ref)
                or self.reservation_id is not None
                or self.lease_token is not None
                or self.lease_expires_at is not None
                or self.reason is not None
            ):
                raise ValueError("framing_proposal_replay_admission_malformed")
        elif (
            self.proposal_ref is not None
            or self.reservation_id is not None
            or self.lease_token is not None
            or self.lease_expires_at is not None
            or not self.reason
        ):
            raise ValueError("framing_proposal_refusal_admission_malformed")


@runtime_checkable
class FramingProposalStore(Protocol):
    """Persist candidate proposals with exact-head CAS and replay reservation."""

    def get_framing_proposal_head(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        actor_subject: str,
        case_id: str,
    ) -> FramingProposalHeadRecord | None:
        """Return the current exact selected proposal head for its owner scope."""
        ...

    def reserve_framing_proposal(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        actor_subject: str,
        case_id: str,
        previous_revision_ref: ArtifactRef | None,
        request_key: str,
        request_digest: str,
        lease_ttl_seconds: int = 300,
        replay_only: bool = False,
    ) -> FramingProposalAdmission:
        """Acquire one pre-compiler lease, replay a commit, or refuse a duplicate."""
        ...

    def commit_framing_proposal(
        self,
        *,
        reservation_id: str,
        lease_token: str,
        proposal_ref: ArtifactRef,
    ) -> FramingProposalHeadRecord:
        """Atomically advance the head and commit the exact replay ref."""
        ...

    def mark_framing_proposal_indeterminate(
        self,
        *,
        reservation_id: str,
        lease_token: str,
    ) -> None:
        """Retain a permanent same-head block after an uncertain compiler outcome."""
        ...


__all__ = [
    "FramingProposalAdmission",
    "FramingProposalAdmissionStatus",
    "FramingProposalHeadRecord",
    "FramingProposalStore",
]
