"""One-use confirmations for a configured, rights-bound model operation."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from threading import Lock
from typing import Annotated
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.llm import LLMSettlementOwnershipError

_Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
_Identifier = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ContextCandidateTerms(_Contract):
    """Server-derived facts about exactly one recipient and operation."""

    profile_id: str
    provider: str
    model: str
    endpoint: str
    purpose: str
    input_sha256: _Digest
    grant_sha256: _Digest
    binding_sha256: _Digest
    tariff_sha256: _Digest
    source_classes: tuple[str, ...] = Field(min_length=1)
    tools: tuple[()]
    cap_usd: str
    max_request_usd: str


class ContextCandidateProposal(ContextCandidateTerms):
    """Public preview without the prompt, source text or grant contents."""

    proposal_id: _Identifier
    digest: _Digest
    expires_at: datetime

    def matches(self, terms: ContextCandidateTerms) -> bool:
        """Recompute the original proposal using current server-owned terms."""
        return self == _proposal(terms, self.proposal_id, self.expires_at)


class ContextCandidateConfirmation(_Contract):
    """The recipient and exact preview the authenticated caller selected."""

    proposal_id: _Identifier
    digest: _Digest
    profile_id: str = Field(min_length=1)

    def selects(self, proposal: ContextCandidateProposal) -> bool:
        """Bind one affirmative choice or cancellation to its exact preview."""
        return (
            self.proposal_id == proposal.proposal_id
            and self.digest == proposal.digest
            and self.profile_id == proposal.profile_id
        )


class ContextCandidateCancellation(_Contract):
    """Whether the operation was withdrawn before the body was released."""

    cancelled: bool


def _proposal(
    terms: ContextCandidateTerms, proposal_id: str, expires_at: datetime
) -> ContextCandidateProposal:
    fields = {
        **terms.model_dump(mode="json"),
        "proposal_id": proposal_id,
        "expires_at": expires_at.isoformat(),
    }
    encoded = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
    return ContextCandidateProposal(
        **terms.model_dump(),
        proposal_id=proposal_id,
        expires_at=expires_at,
        digest="sha256:" + sha256(encoded).hexdigest(),
    )


class ContextCandidateConfirmations:
    """Hold at most one live choice per server-selected recipient and case.

    A restart invalidates pending previews. Consumed choices cannot be replayed.
    The durable attempt ledger separately owns the spend and physical identity.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._pending: ContextCandidateProposal | None = None
        self._claimed = False

    def preview(self, terms: ContextCandidateTerms) -> ContextCandidateProposal:
        """Supersede the previous choice without starting a provider call."""
        proposal = _proposal(terms, uuid4().hex, datetime.now(UTC) + timedelta(minutes=3))
        with self._lock:
            self._pending = proposal
            self._claimed = False
        return proposal

    def cancel(self, selection: ContextCandidateConfirmation) -> bool:
        """Withdraw a preview even if route admission has already started."""
        with self._lock:
            if self._pending is None or not selection.selects(self._pending):
                return False
            self._pending = None
            return True

    def claim(
        self, selection: ContextCandidateConfirmation, terms: ContextCandidateTerms
    ) -> ContextCandidateProposal:
        """Claim the exact live preview once before preparing a request."""
        with self._lock:
            proposal = self._pending
            if (
                proposal is None
                or self._claimed
                or not selection.selects(proposal)
                or not proposal.matches(terms)
                or proposal.expires_at <= datetime.now(UTC)
            ):
                raise LLMSettlementOwnershipError("model_context_confirmation_refused")
            self._claimed = True
            return proposal

    def check(
        self, proposal: ContextCandidateProposal, terms: ContextCandidateTerms, *, release: bool
    ) -> None:
        """Check the chosen scope before reservation and consume at body release."""
        with self._lock:
            if (
                self._pending != proposal
                or not self._claimed
                or proposal.expires_at <= datetime.now(UTC)
                or not proposal.matches(terms)
            ):
                raise LLMSettlementOwnershipError("model_context_confirmation_no_longer_current")
            if release:
                self._pending = None
