"""Bind a user-entered claim candidate to the exact source in a Clerk reading."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from polisyos.runtime.http.services.control.model_context import (
    CANDIDATE_KIND,
    ContextCandidateReading,
    ContextSelection,
)
from polisyos.scientist.evidence.claims.source_semantics import (
    SourceClaimCandidate,
    SourceClaimSemantics,
    persist_source_claim_candidate,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
    from polisyos.core.security import AccessScope
    from polisyos.fabric.ingestion import SourceRightsJournal


_CITATION_ID = re.compile(r"^span-([1-9][0-9]?)$")


def persist_context_source_claim_candidate(
    *,
    store: FileSystemCAS,
    rights: SourceRightsJournal,
    scope: AccessScope,
    selection: ContextSelection,
    reading: ContextCandidateReading,
    context_candidate_ref: ArtifactRef,
    claim_id: str,
    revision: int,
    citation_id: str,
    assertion: SourceClaimSemantics,
) -> ArtifactRef:
    """Persist one explicitly supplied assertion against a current model-context citation.

    The model explanation is never parsed into claim semantics. The caller supplies
    a typed assertion, which remains a candidate until an independently appointed
    reviewer signs a separate ``SourceClaimReview``.
    """
    if (
        scope.principal_type != "user"
        or not scope.user_sub
        or context_candidate_ref.kind != CANDIDATE_KIND
        or context_candidate_ref.manifest_profile_sha256 is None
        or reading.status != "candidate_unverified"
        or reading.authoritative_for
        or reading.context_sha256 is None
        or reading.audit is None
        or reading.audit.operation_binding_status != "bound"
        or reading.audit.candidate_sha256 is None
        or reading.loss is None
        or reading.loss.status != "pass"
    ):
        raise ValueError("context_source_claim_reading_not_current")

    match = _CITATION_ID.fullmatch(citation_id)
    if match is None:
        raise ValueError("context_source_claim_citation_invalid")
    source_index = int(match.group(1)) - 1
    if source_index >= len(selection.sources):
        raise ValueError("context_source_claim_citation_not_selected")

    matching_citations = tuple(
        citation for citation in reading.citations if citation.citation_id == citation_id
    )
    if len(matching_citations) != 1:
        raise ValueError("context_source_claim_citation_not_current")
    if any(omission.citation_id == citation_id for omission in reading.omissions):
        raise ValueError("context_source_claim_context_incomplete")

    citation = matching_citations[0]
    source = selection.sources[source_index]
    if (
        citation.source_id != source.request.source_id
        or citation.representation_ref != source.representation_ref
        or citation.locator != source.span.locator
        or citation.quote != source.span.quote
    ):
        raise ValueError("context_source_claim_source_binding_mismatch")

    candidate = SourceClaimCandidate(
        claim_id=claim_id,
        revision=revision,
        run_id=f"context:{context_candidate_ref.artifact_id}",
        candidate_submitter_id=scope.user_sub,
        assertion=assertion,
        representation_ref=source.representation_ref,
        source_request=source.request,
        span=source.span,
    )
    return persist_source_claim_candidate(
        store,
        candidate,
        rights=rights,
        scope=scope,
        context_candidate_ref=context_candidate_ref,
    )
