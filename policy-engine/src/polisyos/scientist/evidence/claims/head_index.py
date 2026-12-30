"""Authority-owned Claim Ledger roots, heads, and current-state resolution.

The production default is intentionally negative.  This module contains the
mechanism needed by an appointed owner, but repository composition does not
appoint an initialization-policy signer, root issuer, or verifier.  Candidate
Claim bytes therefore cannot become current merely because they are present in
the artifact store.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import sqlite3
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from concurrent.futures import CancelledError as FutureCancelledError
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from types import UnionType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Literal,
    Protocol,
    Union,
    cast,
    get_args,
    get_origin,
    runtime_checkable,
)

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core import artifacts, canon
from polisyos.core import contracts as core_contracts
from polisyos.core.artifacts import (
    CASManifestInventorySnapshot,
    FileSystemCAS,
    InventoryResourceProfile,
    _has_stock_verified_inventory_cursor,
)
from polisyos.core.security import assert_not_owner_delivery_reentry, bind_owner_delivery
from polisyos.scientist.evidence.claims.export import ClaimExportAudience, ClaimLedgerExport
from polisyos.scientist.evidence.claims.lifecycle import AppendOnlyClaimLedger

if TYPE_CHECKING:
    from polisyos.fabric.ingestion import SourceRightsJournal
    from polisyos.scientist.evidence.claims.models import ClaimLedger, ClaimRecord
    from polisyos.scientist.evidence.claims.owner_events import (
        ClaimObjectionAuthority,
        ClaimSupersessionAuthority,
    )

Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
ArtifactRef = artifacts.ArtifactRef
ArtifactStore = artifacts.ArtifactStore
ArtifactWriteOptions = artifacts.ArtifactWriteOptions
CHRONOLOGY_CANON_SPEC = core_contracts.chronology.CHRONOLOGY_CANON_SPEC
EpochValidityBatchTarget = core_contracts.EpochValidityBatchTarget
EpochValidityCompletedBatchEvidenceDenominator = (
    core_contracts.EpochValidityCompletedBatchEvidenceDenominator
)
PersistedEpochValidityBatchEvidence = core_contracts.PersistedEpochValidityBatchEvidence
EpochValidityOwnerSnapshot = core_contracts.EpochValidityOwnerSnapshot
c4_canonical_bytes = core_contracts.c4_canonical_bytes
c4_profile = core_contracts.c4_profile
c4_profile_manifest_is_exact = core_contracts.c4_profile_manifest_is_exact
c4_semantic_digest = core_contracts.c4_semantic_digest
from_canonical_bytes = canon.from_canonical_bytes
to_canonical_bytes = canon.to_canonical_bytes

CLAIM_LEDGER_AUTHORITY_PURPOSE = "claim_ledger_currentness"
_OWNER_SCOPE_PREFIX = b"polisyos.claim-ledger-owner-scope.v1\0"


def _raw_content_hash(raw: bytes) -> Digest:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _read_exact_artifact(
    *,
    store: ArtifactStore,
    ref: ArtifactRef,
    expected_kind: str | None = None,
    expected_media_type: str | None = None,
    expected_schema: artifacts.SchemaInfo | None = None,
) -> bytes:
    """Reload bytes only when the shaped ref and live manifest agree exactly."""

    raw = store.get_bytes(ref)
    manifest = store.get_manifest(ref)
    report = store.verify(ref)
    if (
        not report.ok
        or str(manifest.artifact_id) != str(ref.artifact_id)
        or _raw_content_hash(raw) != str(ref.artifact_id)
        or ref.kind != manifest.kind
        or ref.media_type != manifest.media_type
        or (expected_kind is not None and ref.kind != expected_kind)
        or (expected_media_type is not None and ref.media_type != expected_media_type)
        or (expected_schema is not None and manifest.artifact_schema != expected_schema)
    ):
        raise ValueError("claim_artifact_profile_mismatch")
    return raw


def _unresolved_claim_sources(
    store: ArtifactStore, ledger: AppendOnlyClaimLedger, *, withheld: frozenset[str] = frozenset()
) -> frozenset[str]:
    """Check exact current evidence views without rewriting historical claims.

    A complete store inventory and a retained root can both be valid after one
    selected manifest disappears. Cache only during this read and include the
    manifest profile in the identity. Successful resolution confers no new right.
    """
    from polisyos.scientist.evidence.claims.models import ClaimPublishability, ClaimType

    verified: dict[tuple[str, str, str, str | None], bool] = {}

    def available(ref: ArtifactRef) -> bool:
        key = artifacts.artifact_ref_identity_key(ref)
        if key not in verified:
            try:
                _read_exact_artifact(store=store, ref=ref)
            except (KeyError, OSError, RuntimeError, TypeError, ValueError):
                verified[key] = False
            else:
                verified[key] = True
        return verified[key]

    limited = set()
    for claim in ledger.current_claims:
        if claim.claim_id in withheld:
            continue
        refs = (
            *claim.evidence_refs,
            *claim.counterevidence_refs,
            *claim.reviewer_refs,
            claim.provenance_ref,
            claim.uncertainty_profile_ref,
        )
        missing_required_evidence = (
            claim.publishability is ClaimPublishability.PUBLISHABLE
            and claim.claim_type is not ClaimType.SOURCE_QUALITY
            and not claim.evidence_refs
        )
        if missing_required_evidence or any(not available(ref) for ref in refs if ref is not None):
            limited.add(claim.claim_id)
    return frozenset(limited)


@dataclass(frozen=True, slots=True)
class _ClaimSourceCut:
    expires_at: datetime | None = None
    withheld: frozenset[str] = frozenset()


def _withdrawn_claim_paths(
    ledger: AppendOnlyClaimLedger,
    claims: tuple[ClaimRecord, ...],
    withdrawn: set[str],
    active_evidence: set[tuple[str, str, str | None]],
    store: FileSystemCAS,
) -> frozenset[str]:
    """Follow attributed grants and checked lifecycle descendants without reading revoked bytes."""
    from polisyos.scientist.evidence.claims.owner_events import _read_claim_successor

    def unavailable(claim_id: str, ref: ArtifactRef | None) -> bool:
        return (
            ref is not None
            and str(ref.artifact_id) in withdrawn
            and (claim_id, str(ref.artifact_id), ref.manifest_profile_sha256) not in active_evidence
        )

    current = {claim.claim_id for claim in ledger.current_claims}
    limited: set[str] = set()
    for claim in claims:
        if any(
            unavailable(claim.claim_id, ref)
            for ref in (
                claim.provenance_ref,
                *claim.evidence_refs,
                *claim.counterevidence_refs,
                *claim.reviewer_refs,
                claim.uncertainty_profile_ref,
            )
        ):
            limited.add(claim.claim_id)

    successors: dict[str, set[str]] = {}
    for event in ledger.events:
        if any(
            unavailable(event.claim_id, ref)
            for ref in (
                event.previous_claim_ref,
                event.next_claim_ref,
                *event.evidence_refs,
                *event.reviewer_refs,
            )
        ):
            limited.add(event.claim_id)
        if event.action.value in {"merged", "split"}:
            parents = set(event.metadata["source_claim_ids"])
            children = set(event.metadata["target_claim_ids"])
            if (
                event.claim_id not in parents
                or not parents <= current
                or not children <= current
                or len(parents) != len(event.metadata["source_claim_ids"])
                or len(children) != len(event.metadata["target_claim_ids"])
                or event.next_claim_ref is not None
            ):
                raise _ClaimSourceRightsUnavailable("claim_source_rights_unavailable")
            for parent in parents:
                successors.setdefault(parent, set()).update(children)
        if event.action.value == "superseded":
            target = event.metadata.get("superseded_by_claim_id")
            if event.next_claim_ref is not None:
                try:
                    successor = _read_claim_successor(store, event.next_claim_ref)
                except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
                    raise _ClaimSourceRightsUnavailable("claim_source_rights_unavailable") from exc
                if successor.run_id != ledger.run_id or (
                    target is not None and target != successor.claim_id
                ):
                    raise _ClaimSourceRightsUnavailable("claim_source_rights_unavailable")
                target = successor.claim_id
            elif not isinstance(target, str) or target not in current:
                raise _ClaimSourceRightsUnavailable("claim_source_rights_unavailable")
            successors.setdefault(event.claim_id, set()).add(target)
    pending = list(limited)
    while pending:
        for target in successors.get(pending.pop(), ()):
            if target not in limited:
                limited.add(target)
                pending.append(target)
    if not current - limited or not current & limited:
        raise _ClaimSourceRightsUnavailable("claim_source_rights_unavailable")
    return frozenset(current & limited)


@contextmanager
def _hold_current_claim_source_rights(
    *,
    store: ArtifactStore,
    ledger: AppendOnlyClaimLedger,
    rights: SourceRightsJournal | None,
    audience: ClaimExportAudience,
    public_projection: bool = False,
) -> Iterator[_ClaimSourceCut]:
    """Hold the exact source grants for the duration of a live ledger read."""

    # The original ledger retains source refs even when a subsequent claim is
    # contested or superseded. A candidate may also appear as counterevidence
    # or in a lifecycle event, not only as the current claim's provenance.
    from polisyos.scientist.evidence.claims.ledger import _load_claim_ledger

    base = (
        _load_claim_ledger(store, ledger.base_ledger_ref)
        if ledger.base_ledger_ref is not None
        else None
    )
    claims = tuple(ledger.current_claims) + (tuple(base.claims) if base is not None else ())
    refs: dict[tuple[str, str, str, str | None], ArtifactRef] = {}
    primary: dict[tuple[str, str, str, str | None], list[ClaimRecord]] = {}

    def add(ref: ArtifactRef | None, claim: ClaimRecord | None = None) -> None:
        if ref is None or ref.kind != "scientist.source_claim_candidate":
            return
        key = artifacts.artifact_ref_identity_key(ref)
        refs[key] = ref
        if claim is not None:
            primary.setdefault(key, []).append(claim)

    for claim in claims:
        if "source_rights_event_sha256" in claim.metadata and (
            claim.provenance_ref is None
            or claim.provenance_ref.kind != "scientist.source_claim_candidate"
        ):
            raise _ClaimSourceRightsUnavailable("claim_source_rights_unavailable")
        add(claim.provenance_ref, claim)
        for ref in (
            *claim.evidence_refs,
            *claim.counterevidence_refs,
            *claim.reviewer_refs,
            claim.uncertainty_profile_ref,
        ):
            add(ref)
    for event in ledger.events:
        for ref in (
            event.previous_claim_ref,
            event.next_claim_ref,
            *event.evidence_refs,
            *event.reviewer_refs,
        ):
            add(ref)
    if base is not None:
        for ref in base.source_artifact_refs:
            add(ref)
    if not refs:
        yield _ClaimSourceCut()
        return

    from polisyos.core.security import get_current_access_scope_or_none
    from polisyos.fabric import SourceAccessRefusal, SourceUseRequest
    from polisyos.fabric.ingestion import SourceRightsJournal
    from polisyos.scientist.evidence.claims.source_semantics import (
        _CANDIDATE,
        SourceClaimCandidate,
        _load_selected,
    )

    scope = get_current_access_scope_or_none()
    if (
        type(rights) is not SourceRightsJournal
        or scope is None
        or not isinstance(store, FileSystemCAS)
    ):
        raise _ClaimSourceRightsUnavailable("claim_source_rights_unavailable")
    try:
        requests = []
        bindings = []
        primary_groups = []
        selected_refs = []
        for key, ref in sorted(refs.items(), key=lambda item: (*item[0][:3], item[0][3] or "")):
            binding = rights.source_binding_for_ref(ref)
            if binding is None:
                raise _ClaimSourceRightsUnavailable("claim_source_rights_unavailable")
            head = rights.current_head(binding.grant_id)
            request = SourceUseRequest.model_validate(
                {field: getattr(head.grant, field) for field in SourceUseRequest.model_fields}
            )
            if request.audience != audience.value or (
                binding.grant_id,
                binding.source_id,
                binding.source_sha256,
            ) != (request.grant_id, request.source_id, request.source_sha256):
                raise _ClaimSourceRightsUnavailable("claim_source_rights_unavailable")
            requests.append(request)
            bindings.append(binding)
            selected_refs.append(ref)
            primary_groups.append(primary.get(key, []))
    except _ClaimSourceRightsUnavailable:
        raise
    except (KeyError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error) as error:
        raise _ClaimSourceRightsUnavailable("claim_source_rights_unavailable") from error

    try:
        with ExitStack() as stack:
            try:
                withdrawn: set[str] = set()
                active_evidence: set[tuple[str, str, str | None]] = set()
                if public_projection and audience is ClaimExportAudience.PUBLIC:
                    heads = stack.enter_context(
                        rights.hold_release_projection(
                            scope,
                            tuple(requests),
                            grant_events=tuple(b.grant_event_sha256 for b in bindings),
                        )
                    )
                else:
                    heads = stack.enter_context(
                        rights.admit_many(scope, tuple(requests), ("read", "release"))
                    )
                for ref, request, owners, binding, head in zip(
                    selected_refs, requests, primary_groups, bindings, heads, strict=True
                ):
                    if head is None:
                        # Only an attributed withdrawal can be isolated. Do not
                        # read revoked bytes to infer missing associations.
                        source_edges = [
                            edge
                            for edge in store.get_manifest(ref).inputs
                            if edge.role == "source_representation"
                        ]
                        if (
                            not owners
                            or ref.manifest_profile_sha256 is None
                            or len(source_edges) != 1
                            or any(
                                claim.metadata.get("source_rights_event_sha256")
                                != binding.grant_event_sha256
                                or not any(
                                    edge.artifact_id == source_edges[0].artifact_id
                                    and edge.manifest_profile_sha256
                                    == source_edges[0].manifest_profile_sha256
                                    for edge in claim.evidence_refs
                                )
                                for claim in owners
                            )
                        ):
                            raise _ClaimSourceRightsUnavailable("claim_source_rights_unavailable")
                        withdrawn.update((str(ref.artifact_id), str(source_edges[0].artifact_id)))
                        continue
                    # Read the selected source candidate only after the journal
                    # has admitted and locked the corresponding signed grant.
                    candidate = _load_selected(store, ref, _CANDIDATE, SourceClaimCandidate)
                    if (
                        candidate.source_request != request
                        or binding.grant_event_sha256 != head.grant_event_sha256
                        or any(
                            candidate.claim_id != claim.claim_id
                            or candidate.run_id != claim.run_id
                            or (
                                claim.publishability.value == "publishable"
                                and candidate.representation_ref not in claim.evidence_refs
                            )
                            or (
                                claim.metadata.get("source_rights_event_sha256") is not None
                                and claim.metadata["source_rights_event_sha256"]
                                != head.grant_event_sha256
                            )
                            or (
                                claim.publishability.value == "publishable"
                                and claim.metadata.get("source_rights_event_sha256") is None
                            )
                            for claim in owners
                        )
                    ):
                        raise _ClaimSourceRightsUnavailable("claim_source_rights_unavailable")
                    # An independently issued, current grant may cover the same
                    # representation. Its scope applies only to that primary claim.
                    representation = candidate.representation_ref
                    active_evidence.update(
                        (
                            claim.claim_id,
                            str(representation.artifact_id),
                            representation.manifest_profile_sha256,
                        )
                        for claim in owners
                        if claim.metadata.get("source_rights_event_sha256")
                        == head.grant_event_sha256
                    )
            except _ClaimSourceRightsUnavailable:
                raise
            except (KeyError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error) as error:
                raise _ClaimSourceRightsUnavailable("claim_source_rights_unavailable") from error
            yield _ClaimSourceCut(
                expires_at=min(
                    (head.grant.expires_at for head in heads if head is not None), default=None
                ),
                withheld=_withdrawn_claim_paths(ledger, claims, withdrawn, active_evidence, store)
                if withdrawn
                else frozenset(),
            )
    except (SourceAccessRefusal, sqlite3.Error) as error:
        # Exit rechecks expiry under the same journal transaction before any
        # result is returned. Surface that refusal exactly as initial denial.
        raise _ClaimSourceRightsUnavailable("claim_source_rights_unavailable") from error


def _persist_profiled_statement(
    *,
    store: ArtifactStore,
    record: str,
    value: BaseModel,
) -> tuple[ArtifactRef, Digest]:
    """Persist and immediately read back one exact frozen C4 statement."""

    profile = c4_profile(record)
    raw = c4_canonical_bytes(record, value)
    ref = store.put_bytes(
        raw,
        ArtifactWriteOptions(
            kind=profile.kind,
            media_type=profile.media_type,
            schema=artifacts.SchemaInfo(
                name=profile.schema_name,
                version=profile.schema_version,
            ),
            canon=artifacts.CanonInfo.from_spec(profile.canon_spec),
        ),
    )
    observed = store.get_bytes(ref)
    manifest = store.get_manifest(ref)
    report = store.verify(ref)
    if (
        not report.ok
        or observed != raw
        or _raw_content_hash(observed) != str(ref.artifact_id)
        or not c4_profile_manifest_is_exact(
            record,
            ref=ref,
            manifest=manifest,
            raw=observed,
        )
    ):
        raise ValueError("claim_profiled_statement_readback_mismatch")
    return ref, c4_semantic_digest(record, value)


def _read_profiled_statement(
    *,
    store: ArtifactStore,
    record: str,
    ref: ArtifactRef,
    model: type[_StrictFrozenModel],
) -> _StrictFrozenModel:
    """Reload one exact frozen C4 statement without trusting its shaped ref."""
    from polisyos.core.artifacts import load_core_json_artifact

    profile = c4_profile(record)
    raw = store.get_bytes(ref)
    manifest = store.get_manifest(ref)
    report = store.verify(ref)
    if (
        ref.kind != profile.kind
        or ref.media_type != profile.media_type
        or not report.ok
        or _raw_content_hash(raw) != str(ref.artifact_id)
        or not c4_profile_manifest_is_exact(
            record,
            ref=ref,
            manifest=manifest,
            raw=raw,
        )
    ):
        raise ValueError("claim_profiled_statement_profile_mismatch")
    parsed = model.model_validate(load_core_json_artifact(store, ref, raw_payload_bytes=raw))
    if c4_canonical_bytes(record, parsed) != raw:
        raise ValueError("claim_profiled_statement_canonical_mismatch")
    return parsed


class _StrictFrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _ClaimRootDenominatorMismatch(ValueError):
    """Internal discriminator for an independently observed root-set mismatch."""


class _ClaimRootSelectedPacketViewNotEstablished(ValueError):
    """A packet-selected view is outside the owner's default-profile census."""


class _ClaimRootFilesystemIdentityNotEstablished(ValueError):
    """The independent filesystem observer is not bound to the supplied store."""


class _ClaimBatchAlreadyApplied(Exception):
    """Internal control result for a fully verified idempotent bridge retry."""

    def __init__(self, result: PersistedClaimLifecycleBridgeResult) -> None:
        super().__init__(str(result.bridge_result_ref.artifact_id))
        self.result = result


class _ClaimSourceRightsUnavailable(ValueError):
    """A live source-dependent read could not be admitted."""


class _ClaimEpochSnapshotUnavailable(ValueError):
    """The completed-batch owner could not hold the observed denominator."""


class _ClaimExportConsumerError(Exception):
    """Keep a consumer's failure distinct from an owner verification failure."""

    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))
        self.error = error


class ClaimDeliveryLease:
    """Cooperative deadline for one fenced async delivery effect.

    Call ``await checkpoint()`` immediately before each send. The lease
    becomes invalid when the owning callback ends.
    """

    def __init__(self, *, deadline: float, source_expiry: datetime | None) -> None:
        self._deadline = deadline
        self._source_expiry = source_expiry
        self._active = True

    def __call__(self) -> float:
        """Return remaining seconds, or refuse an expired or closed lease."""
        if not self._active:
            raise RuntimeError("claim_export_lease_closed")
        remaining = self._deadline - time.monotonic()
        if self._source_expiry is not None:
            remaining = min(remaining, (self._source_expiry - datetime.now(UTC)).total_seconds())
        if remaining <= 0:
            raise TimeoutError("claim_export_deadline_elapsed")
        return remaining

    async def checkpoint(self) -> float:
        """Refuse caller cancellation as well as expiry before a send."""
        import anyio

        await anyio.lowlevel.checkpoint_if_cancelled()
        return self()

    def _close(self) -> None:
        self._active = False


class ClaimLedgerOwnerKeyDerivationInput(_StrictFrozenModel):
    """Content-bound inputs from which an owner scope is recomputed."""

    base_claims_ref: ArtifactRef
    base_claims_content_hash: Digest
    requested_authority_purpose: str = Field(min_length=1)


def derive_claim_ledger_owner_scope_ref(
    value: ClaimLedgerOwnerKeyDerivationInput,
) -> Digest:
    """Recompute the owner scope from candidate bytes and requested purpose."""

    mapping = value.model_dump(mode="json", exclude_none=False)
    encoded = to_canonical_bytes(mapping, CHRONOLOGY_CANON_SPEC)
    preimage = _OWNER_SCOPE_PREFIX + len(encoded).to_bytes(8, "big") + encoded
    return "sha256:" + hashlib.sha256(preimage).hexdigest()


class ClaimLedgerOwnerKey(_StrictFrozenModel):
    """Owner-qualified key for one immutable-root Claim Ledger lineage."""

    scope_ref: Digest
    claim_owner_ref: str = Field(min_length=1)
    authority_purpose: str = Field(min_length=1)
    derivation_input: ClaimLedgerOwnerKeyDerivationInput | None = None

    @model_validator(mode="after")
    def _scope_is_recomputed_when_derivation_is_present(self) -> ClaimLedgerOwnerKey:
        derivation = self.derivation_input
        if derivation is None:
            raise ValueError("claim_owner_derivation_missing")
        if self.scope_ref != derive_claim_ledger_owner_scope_ref(derivation):
            raise ValueError("claim_owner_scope_mismatch")
        if self.authority_purpose != derivation.requested_authority_purpose:
            raise ValueError("claim_owner_authority_purpose_mismatch")
        return self


class ClaimLedgerIssuanceNonReceipt(_StrictFrozenModel):
    """Typed refusal to issue or verify one immutable Claim Ledger root."""

    status: Literal["not_established", "rejected"]
    code: Literal[
        "claim_root_issuance_not_established",
        "claim_root_issuance_content_mismatch",
        "claim_root_denominator_mismatch",
        "claim_root_selected_packet_view_not_established",
        "claim_root_filesystem_identity_not_established",
        "claim_root_provenance_untrusted",
    ]


class ClaimLedgerHeadResolutionNonReceipt(_StrictFrozenModel):
    """Typed refusal to treat any Claim Ledger artifact as current."""

    result_kind: Literal["non_receipt"] = "non_receipt"
    status: Literal["not_established", "rejected"]
    code: Literal[
        "claim_head_absent",
        "claim_head_issuance_unverified",
        "claim_head_content_mismatch",
        "claim_head_conflict",
        "claim_owner_event_authority_unappointed",
        "claim_owner_event_rejected",
        "claim_objection_authority_unappointed",
        "claim_objection_candidate_rejected",
        "claim_objection_rejected",
        "claim_objection_decision_currentness_not_established",
        "claim_objection_decision_packet_not_current",
        "claim_historical_transition_profile_unsupported",
        "claim_source_rights_unavailable",
        "claim_epoch_snapshot_unavailable",
    ]


class ClaimLedgerCandidateProjection(_StrictFrozenModel):
    """Non-authoritative summary of candidate bytes before root issuance."""

    ledger_summary: dict[str, Any]
    blocked_summary: dict[str, Any]


class ClaimLedgerPreparationStatement(_StrictFrozenModel):
    """Non-self-referential preparation for one candidate initial ledger."""

    schema_version: Literal["polisyos.claim-ledger.preparation.v1"] = (
        "polisyos.claim-ledger.preparation.v1"
    )
    owner_key: ClaimLedgerOwnerKey
    base_claims_ref: ArtifactRef
    base_claims_content_hash: Digest
    source_artifact_refs: tuple[ArtifactRef, ...]
    source_artifact_content_hashes: tuple[Digest, ...]
    initialization_policy_ref: ArtifactRef
    initialization_policy_content_hash: Digest
    initialization_policy_verifier_provenance_ref: ArtifactRef
    initial_ledger_ref: ArtifactRef
    initial_ledger_content_hash: Digest

    @model_validator(mode="after")
    def _source_refs_and_hashes_biject(self) -> ClaimLedgerPreparationStatement:
        if len(self.source_artifact_refs) != len(self.source_artifact_content_hashes):
            raise ValueError("claim_preparation_source_ref_hash_count_mismatch")
        if len({str(ref.artifact_id) for ref in self.source_artifact_refs}) != len(
            self.source_artifact_refs
        ):
            raise ValueError("claim_preparation_source_ref_duplicate")
        derivation = self.owner_key.derivation_input
        if derivation is None:  # Defensive for pre-validation shaped objects.
            raise ValueError("claim_owner_derivation_missing")
        if (
            self.base_claims_ref != derivation.base_claims_ref
            or self.base_claims_content_hash != derivation.base_claims_content_hash
            or self.owner_key.authority_purpose != derivation.requested_authority_purpose
        ):
            raise ValueError("claim_preparation_owner_derivation_mismatch")
        return self


class PreparedClaimLedgerInitialization(_StrictFrozenModel):
    """Sealed handle returned before a decision packet is advertised."""

    preparation_ref: ArtifactRef
    preparation_content_hash: Digest
    owner_key: ClaimLedgerOwnerKey
    initial_ledger_ref: ArtifactRef
    initial_ledger_content_hash: Digest


class ClaimLedgerRootBasisStatement(_StrictFrozenModel):
    """Exact packet, ledger, preparation and denominator join for one root."""

    owner_key: ClaimLedgerOwnerKey
    preparation_ref: ArtifactRef
    preparation_content_hash: Digest
    decision_packet_ref: ArtifactRef
    decision_packet_content_hash: Digest
    initial_ledger_ref: ArtifactRef
    initial_ledger_content_hash: Digest
    denominator_receipt_ref: ArtifactRef
    denominator_receipt_content_hash: Digest


class ClaimLedgerRootStatement(_StrictFrozenModel):
    """Immutable Claim root issued over an exact root basis."""

    schema_version: Literal["polisyos.claim-ledger.root.v1"] = "polisyos.claim-ledger.root.v1"
    root_identity: Digest
    basis_ref: ArtifactRef
    basis_content_hash: Digest
    issuance_evidence_ref: ArtifactRef
    issuance_evidence_content_hash: Digest
    issuance_verifier_provenance_ref: ArtifactRef

    @model_validator(mode="after")
    def _root_identity_is_the_exact_basis(self) -> ClaimLedgerRootStatement:
        if self.root_identity != self.basis_content_hash:
            raise ValueError("claim_root_identity_basis_mismatch")
        return self


class PersistedClaimLedgerRoot(_StrictFrozenModel):
    """Readback-bound handle for an immutable Claim root."""

    root_receipt_ref: ArtifactRef
    root_receipt_content_hash: Digest
    statement: ClaimLedgerRootStatement


class ClaimLedgerRootVerificationReceipt(_StrictFrozenModel):
    """Independent exact-root verification statement."""

    root_ref: ArtifactRef
    root_content_hash: Digest
    verifier_provenance_ref: ArtifactRef
    disposition: Literal["verified"] = "verified"


class VerifiedClaimLedgerIssuance(_StrictFrozenModel):
    """Positive root issuance plus independently persisted verifier receipt."""

    root: PersistedClaimLedgerRoot
    verifier_receipt_ref: ArtifactRef
    verifier_receipt_content_hash: Digest
    predicate_class: Literal["independently_reconciled"] = "independently_reconciled"


class ClaimLedgerHeadStatement(_StrictFrozenModel):
    """Non-self-referential current-head statement for one immutable root."""

    schema_version: Literal["polisyos.claim-ledger.head.v1"] = "polisyos.claim-ledger.head.v1"
    root_identity: Digest
    root_receipt_ref: ArtifactRef
    root_receipt_content_hash: Digest
    owner_key: ClaimLedgerOwnerKey
    ledger_artifact_ref: ArtifactRef
    ledger_raw_cas_hash: Digest
    generation: int = Field(ge=0)
    predecessor_head_ref: ArtifactRef | None
    bridge_result_refs: tuple[ArtifactRef, ...]
    issuance_verifier_receipt_ref: ArtifactRef
    issuance_verifier_receipt_content_hash: Digest

    @model_validator(mode="after")
    def _predecessor_shape_matches_generation(self) -> ClaimLedgerHeadStatement:
        if self.generation == 0 and self.predecessor_head_ref is not None:
            raise ValueError("claim_head_genesis_has_predecessor")
        if self.generation > 0 and self.predecessor_head_ref is None:
            raise ValueError("claim_head_entry_predecessor_missing")
        bridge_ids = tuple(str(ref.artifact_id) for ref in self.bridge_result_refs)
        if len(bridge_ids) != len(set(bridge_ids)):
            raise ValueError("claim_head_bridge_result_duplicate")
        return self


class PersistedClaimLedgerHead(_StrictFrozenModel):
    """Persisted Claim head with its ref outside the statement preimage."""

    head_ref: ArtifactRef
    head_content_hash: Digest
    statement: ClaimLedgerHeadStatement

    @model_validator(mode="after")
    def _statement_hash_is_recomputed(self) -> PersistedClaimLedgerHead:
        if self.head_content_hash != c4_semantic_digest(
            "claim_ledger_head",
            self.statement,
        ):
            raise ValueError("claim_persisted_head_content_hash_mismatch")
        return self


class ClaimLedgerLifecycleLimitation(_StrictFrozenModel):
    """One owner-derived lifecycle limitation on the current Claim head."""

    claim_id: str = Field(min_length=1)
    action: Literal[
        "blocked",
        "invalidated",
        "marked_stale",
        "merged",
        "review_required",
        "split",
        "superseded",
        "withdrawn",
    ]


class ClaimLedgerCurrentHeadProjection(_StrictFrozenModel):
    """Exact consumer view derived from one verified head and owner export."""

    schema_version: Literal[
        "polisyos.claim-ledger.current-head-projection.v1",
        "polisyos.claim-ledger.current-head-projection.v2",
    ] = "polisyos.claim-ledger.current-head-projection.v1"
    run_id: str = Field(min_length=1)
    owner_key: ClaimLedgerOwnerKey
    root_identity: Digest
    root_receipt_ref: ArtifactRef
    root_receipt_content_hash: Digest
    head_ref: ArtifactRef
    head_content_hash: Digest
    head_generation: int = Field(ge=0)
    ledger_artifact_ref: ArtifactRef
    ledger_raw_cas_hash: Digest
    issuance_verifier_receipt_ref: ArtifactRef
    issuance_verifier_receipt_content_hash: Digest
    claim_currentness: Literal["current", "not_established"]
    claim_bridge_pending: bool
    completed_batch_denominator_established: bool
    pending_receipt_refs: tuple[Digest, ...] = ()
    pending_batch_receipt_refs: tuple[Digest, ...] = ()
    epoch_pending_batch_ids: tuple[str, ...] = Field(default=(), exclude_if=lambda rows: not rows)
    pending_affected_claim_ids: tuple[str, ...] = ()
    pending_mapping_unresolved: bool = False
    lifecycle_limitations: tuple[ClaimLedgerLifecycleLimitation, ...] = ()
    predicate_class: Literal["independently_reconciled"] = "independently_reconciled"

    @model_validator(mode="after")
    def _owner_view_is_total_and_canonical(self) -> ClaimLedgerCurrentHeadProjection:
        if self.owner_key.authority_purpose != CLAIM_LEDGER_AUTHORITY_PURPOSE:
            raise ValueError("claim_current_head_authority_purpose_mismatch")
        if bool(self.epoch_pending_batch_ids) != self.schema_version.endswith(".v2"):
            raise ValueError("claim_current_head_schema_epoch_pending_mismatch")
        for values, code in (
            (self.pending_receipt_refs, "claim_current_head_pending_refs_not_canonical"),
            (
                self.pending_batch_receipt_refs,
                "claim_current_head_pending_batches_not_canonical",
            ),
            (self.epoch_pending_batch_ids, "claim_current_head_epoch_batches_not_canonical"),
            (
                self.pending_affected_claim_ids,
                "claim_current_head_pending_claims_not_canonical",
            ),
        ):
            if values != tuple(sorted(set(values))):
                raise ValueError(code)
        limitations = tuple((row.claim_id, row.action) for row in self.lifecycle_limitations)
        if limitations != tuple(sorted(set(limitations))):
            raise ValueError("claim_current_head_lifecycle_not_canonical")
        expected_pending = bool(
            self.pending_receipt_refs
            or self.pending_batch_receipt_refs
            or self.epoch_pending_batch_ids
        )
        if self.claim_bridge_pending != expected_pending:
            raise ValueError("claim_owner_pending_projection_invalid")
        if self.epoch_pending_batch_ids and not self.pending_mapping_unresolved:
            raise ValueError("claim_owner_pending_projection_invalid")
        expected_currentness = (
            "current"
            if not expected_pending and self.completed_batch_denominator_established
            else "not_established"
        )
        if self.claim_currentness != expected_currentness:
            raise ValueError("claim_owner_pending_projection_invalid")
        if (
            not expected_pending
            and self.completed_batch_denominator_established
            and (self.pending_affected_claim_ids or self.pending_mapping_unresolved)
        ):
            raise ValueError("claim_owner_pending_projection_invalid")
        return self


def project_claim_ledger_current_head(
    *,
    head: PersistedClaimLedgerHead,
    claim_export: ClaimLedgerExport,
) -> ClaimLedgerCurrentHeadProjection:
    """Bind one owner export to the exact verified head read by its consumer."""

    metadata = claim_export.metadata
    pending = metadata.get("claim_bridge_pending")
    currentness = metadata.get("claim_currentness")
    pending_refs = metadata.get("pending_receipt_refs")
    batch_refs = metadata.get("pending_batch_receipt_refs")
    epoch_pending_ids = metadata.get("epoch_pending_batch_ids", [])
    affected = metadata.get("pending_affected_claim_ids")
    unresolved = metadata.get("pending_mapping_unresolved")
    denominator_established = metadata.get("completed_batch_denominator_established")
    lifecycle = metadata.get("lifecycle_limitation_by_claim")
    if (
        not isinstance(pending, bool)
        or currentness not in {"current", "not_established"}
        or not isinstance(pending_refs, list)
        or not isinstance(batch_refs, list)
        or not isinstance(epoch_pending_ids, list)
        or not isinstance(affected, list)
        or not isinstance(unresolved, bool)
        or not isinstance(denominator_established, bool)
        or not isinstance(lifecycle, Mapping)
        or any(
            not isinstance(value, str)
            for value in (*pending_refs, *batch_refs, *epoch_pending_ids, *affected)
        )
        or any(
            not isinstance(claim_id, str) or not isinstance(action, str)
            for claim_id, action in lifecycle.items()
        )
    ):
        raise ValueError("claim_owner_pending_projection_invalid")
    projection = ClaimLedgerCurrentHeadProjection(
        schema_version=(
            "polisyos.claim-ledger.current-head-projection.v2"
            if epoch_pending_ids
            else "polisyos.claim-ledger.current-head-projection.v1"
        ),
        run_id=claim_export.run_id,
        owner_key=head.statement.owner_key,
        root_identity=head.statement.root_identity,
        root_receipt_ref=head.statement.root_receipt_ref,
        root_receipt_content_hash=head.statement.root_receipt_content_hash,
        head_ref=head.head_ref,
        head_content_hash=head.head_content_hash,
        head_generation=head.statement.generation,
        ledger_artifact_ref=head.statement.ledger_artifact_ref,
        ledger_raw_cas_hash=head.statement.ledger_raw_cas_hash,
        issuance_verifier_receipt_ref=(head.statement.issuance_verifier_receipt_ref),
        issuance_verifier_receipt_content_hash=(
            head.statement.issuance_verifier_receipt_content_hash
        ),
        claim_currentness=currentness,
        claim_bridge_pending=pending,
        completed_batch_denominator_established=denominator_established,
        pending_receipt_refs=tuple(pending_refs),
        pending_batch_receipt_refs=tuple(batch_refs),
        epoch_pending_batch_ids=tuple(epoch_pending_ids),
        pending_affected_claim_ids=tuple(affected),
        pending_mapping_unresolved=unresolved,
        lifecycle_limitations=tuple(
            ClaimLedgerLifecycleLimitation(claim_id=claim_id, action=action)
            for claim_id, action in sorted(lifecycle.items())
        ),
    )
    if claim_export.audience.value == "public":
        by_id = {claim.claim_id: claim for claim in claim_export.claims}
        frozen_ids = set(by_id) if projection.pending_mapping_unresolved else set(affected)
        if any(
            claim_id not in by_id
            or by_id[claim_id].visible
            or claim_id not in claim_export.omitted_claim_ids
            for claim_id in frozen_ids
        ):
            raise ValueError("claim_owner_pending_public_projection_bypass")
    return projection


class PacketBoundClaimLedgerSnapshot(_StrictFrozenModel):
    """Private source snapshot resolved by the owner under its current-head lock.

    Raw ledger contents and PUBLIC eligibility remain distinct: this artifact
    carries the full retained source, including material that cannot be public.
    Constructing the model does not establish the owner's issuance authority.
    """

    decision_packet_ref: ArtifactRef
    decision_packet_content_hash: Digest
    head: PersistedClaimLedgerHead
    ledger: AppendOnlyClaimLedger
    public_export: ClaimLedgerExport
    current_head_projection: ClaimLedgerCurrentHeadProjection

    @model_validator(mode="after")
    def _snapshot_views_share_one_source(self) -> PacketBoundClaimLedgerSnapshot:
        if (
            self.decision_packet_ref.kind != "scientist.decision_packet"
            or self.decision_packet_ref.media_type != "application/json"
            or self.decision_packet_content_hash != str(self.decision_packet_ref.artifact_id)
            or self.public_export.audience is not ClaimExportAudience.PUBLIC
            or self.ledger.run_id != self.public_export.run_id
            or self.current_head_projection
            != project_claim_ledger_current_head(head=self.head, claim_export=self.public_export)
            or _raw_content_hash(
                to_canonical_bytes(self.ledger, canon.CanonSpec(forbid_floats=False))
            )
            != self.head.statement.ledger_raw_cas_hash
        ):
            raise ValueError("claim_packet_snapshot_source_mismatch")
        return self


class ClaimLedgerHeadReadbackStatement(_StrictFrozenModel):
    """Durability readback for one atomic Claim-head pointer change."""

    schema_version: Literal["polisyos.claim-ledger.head-readback.v1"] = (
        "polisyos.claim-ledger.head-readback.v1"
    )
    owner_key: ClaimLedgerOwnerKey
    root_identity: Digest
    expected_prior_head_ref: ArtifactRef | None
    observed_head_ref: ArtifactRef
    observed_head_content_hash: Digest
    observed_generation: int = Field(ge=0)
    durable_pointer_content_hash: Digest
    disposition: Literal["verified"] = "verified"


class ClaimLedgerHeadAdvanced(_StrictFrozenModel):
    """Successful durable head advance after readback under the same lock."""

    result_kind: Literal["advanced"] = "advanced"
    owner_key: ClaimLedgerOwnerKey
    root_identity: Digest
    prior_head_ref: ArtifactRef | None
    new_head: PersistedClaimLedgerHead
    durable_pointer_content_hash: Digest
    readback_receipt_ref: ArtifactRef

    @model_validator(mode="after")
    def _new_head_binds_result(self) -> ClaimLedgerHeadAdvanced:
        statement = self.new_head.statement
        if statement.owner_key != self.owner_key or statement.root_identity != self.root_identity:
            raise ValueError("claim_head_advance_owner_or_root_mismatch")
        if statement.predecessor_head_ref != self.prior_head_ref:
            raise ValueError("claim_head_advance_predecessor_mismatch")
        return self


class ClaimLedgerHeadAdvanceConflict(_StrictFrozenModel):
    """CAS conflict that preserves both the expected and observed heads."""

    result_kind: Literal["conflict"] = "conflict"
    owner_key: ClaimLedgerOwnerKey
    expected_head_ref: ArtifactRef | None
    observed_head_ref: ArtifactRef | None


ClaimLedgerHeadAdvanceReceipt = Annotated[
    ClaimLedgerHeadAdvanced | ClaimLedgerHeadAdvanceConflict | ClaimLedgerHeadResolutionNonReceipt,
    Field(discriminator="result_kind"),
]


class DecisionPacketRootRow(_StrictFrozenModel):
    """One canonical packet-to-ledger row in the owner root denominator."""

    decision_packet_ref: ArtifactRef | None
    decision_packet_content_hash: Digest | None
    ledger_artifact_ref: ArtifactRef
    ledger_raw_cas_hash: Digest

    @model_validator(mode="after")
    def _packet_ref_and_hash_pair(self) -> DecisionPacketRootRow:
        if (self.decision_packet_ref is None) != (self.decision_packet_content_hash is None):
            raise ValueError("claim_root_row_packet_ref_hash_mismatch")
        return self


class DecisionPacketRootSnapshotStatement(_StrictFrozenModel):
    """Canonical owner walk over every packet/root candidate row."""

    schema_version: Literal["polisyos.claim-ledger.decision-packet-root-snapshot.v1"] = (
        "polisyos.claim-ledger.decision-packet-root-snapshot.v1"
    )
    row_count: int = Field(ge=0)
    ordered_rows: tuple[DecisionPacketRootRow, ...]
    verifier_provenance_ref: ArtifactRef

    @model_validator(mode="after")
    def _rows_are_complete_and_canonical(self) -> DecisionPacketRootSnapshotStatement:
        if self.row_count != len(self.ordered_rows):
            raise ValueError("claim_root_snapshot_row_count_mismatch")
        keys = tuple(
            (
                "" if row.decision_packet_ref is None else str(row.decision_packet_ref.artifact_id),
                str(row.ledger_artifact_ref.artifact_id),
            )
            for row in self.ordered_rows
        )
        if keys != tuple(sorted(keys)) or len(keys) != len(set(keys)):
            raise ValueError("claim_root_snapshot_rows_not_canonical_unique")
        return self


class DecisionPacketRootSnapshot(_StrictFrozenModel):
    """Persisted owner snapshot and exact statement."""

    snapshot_ref: ArtifactRef
    snapshot_content_hash: Digest
    statement: DecisionPacketRootSnapshotStatement


class ClaimLedgerRootAssessment(_StrictFrozenModel):
    """One ledger's exact root-registration disposition."""

    decision_packet_ref: ArtifactRef | None
    ledger_artifact_ref: ArtifactRef
    ledger_raw_cas_hash: Digest
    root_identity: Digest | None
    root_receipt_ref: ArtifactRef | None
    root_receipt_content_hash: Digest | None
    root_issuance_evidence_ref: ArtifactRef | None
    owner_key: ClaimLedgerOwnerKey | None
    disposition: Literal["registered", "migration_required", "not_established"]
    failure_code: str | None

    @model_validator(mode="after")
    def _registered_rows_have_complete_authority(self) -> ClaimLedgerRootAssessment:
        authority_values = (
            self.root_identity,
            self.root_receipt_ref,
            self.root_receipt_content_hash,
            self.root_issuance_evidence_ref,
            self.owner_key,
        )
        if self.disposition == "registered":
            if any(value is None for value in authority_values) or self.failure_code is not None:
                raise ValueError("claim_root_registered_authority_incomplete")
        elif self.failure_code is None:
            raise ValueError("claim_root_nonregistered_failure_code_missing")
        return self


class ClaimLedgerRootDenominatorReceipt(_StrictFrozenModel):
    """Owner snapshot independently reconciled to a complete ArtifactStore walk."""

    owner_snapshot_ref: ArtifactRef
    owner_snapshot_content_hash: Digest
    independent_walk_content_hash: Digest
    owner_snapshot_row_count: int = Field(ge=0)
    independent_walk_row_count: int = Field(ge=0)
    declared_root_count: int = Field(ge=0)
    assessments: tuple[ClaimLedgerRootAssessment, ...]
    denominator_hash: Digest
    predicate_class: Literal["independently_reconciled"] = "independently_reconciled"

    @model_validator(mode="after")
    def _walk_counts_and_assessments_biject(self) -> ClaimLedgerRootDenominatorReceipt:
        if (
            self.owner_snapshot_row_count != self.independent_walk_row_count
            or self.declared_root_count != len(self.assessments)
            or self.owner_snapshot_row_count != self.declared_root_count
        ):
            raise ValueError("claim_root_denominator_count_mismatch")
        if self.denominator_hash != c4_semantic_digest(
            "claim_ledger_root_denominator",
            self,
        ):
            raise ValueError("claim_root_denominator_hash_mismatch")
        return self


def _annotation_model(annotation: object) -> type[BaseModel] | None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    origin = get_origin(annotation)
    if origin in {UnionType, Union}:
        for member in get_args(annotation):
            model = _annotation_model(member)
            if model is not None:
                return model
    return None


def _sequence_item(annotation: object) -> object | None:
    origin = get_origin(annotation)
    if origin in {list, tuple}:
        args = get_args(annotation)
        return args[0] if args else None
    if origin in {UnionType, Union}:
        for member in get_args(annotation):
            item = _sequence_item(member)
            if item is not None:
                return item
    return None


def _derive_dependency_paths(
    model: type[BaseModel],
    *,
    prefix: str = "",
) -> set[str]:
    """Derive reference-bearing paths without enumerating Claim field names."""

    paths: set[str] = set()
    for name, model_field in model.model_fields.items():
        annotation = model_field.annotation
        item = _sequence_item(annotation)
        item_model = _annotation_model(item) if item is not None else None
        direct_model = _annotation_model(annotation)
        if name == "source_attribution":
            paths.add(f"{prefix}{name}[]")
            continue
        if name.endswith("_refs"):
            suffix = "[].artifact_id" if item_model is ArtifactRef else "[]"
            paths.add(f"{prefix}{name}{suffix}")
            continue
        if name.endswith("_ref"):
            suffix = ".artifact_id" if direct_model is ArtifactRef else ""
            paths.add(f"{prefix}{name}{suffix}")
            continue
        if item_model is not None and item_model is not ArtifactRef:
            paths.update(
                _derive_dependency_paths(
                    item_model,
                    prefix=f"{prefix}{name}[].",
                )
            )
    return paths


class ClaimDependencyClaimAssociation(_StrictFrozenModel):
    """One dependency value bound to exactly the claims that carry it."""

    dependency_ref: str = Field(min_length=1)
    ordered_claim_ids: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _claim_ids_are_canonical_unique(self) -> ClaimDependencyClaimAssociation:
        if self.ordered_claim_ids != tuple(sorted(set(self.ordered_claim_ids))):
            raise ValueError("claim_dependency_association_ids_not_canonical_unique")
        return self


class ClaimDependencyDenominatorRow(_StrictFrozenModel):
    """One registered ClaimRecord dependency path and its extracted targets."""

    field_path: str = Field(min_length=1)
    dependency_kind: str = Field(min_length=1)
    ordered_dependency_refs: tuple[str, ...]
    ordered_claim_ids: tuple[str, ...]
    ordered_dependency_claim_associations: tuple[ClaimDependencyClaimAssociation, ...]

    @model_validator(mode="after")
    def _values_are_canonical_unique(self) -> ClaimDependencyDenominatorRow:
        if self.ordered_dependency_refs != tuple(sorted(set(self.ordered_dependency_refs))):
            raise ValueError("claim_dependency_refs_not_canonical_unique")
        if self.ordered_claim_ids != tuple(sorted(set(self.ordered_claim_ids))):
            raise ValueError("claim_dependency_claim_ids_not_canonical_unique")
        association_refs = tuple(
            row.dependency_ref for row in self.ordered_dependency_claim_associations
        )
        if association_refs != tuple(sorted(set(association_refs))):
            raise ValueError("claim_dependency_associations_not_canonical_unique")
        if association_refs != self.ordered_dependency_refs:
            raise ValueError("claim_dependency_association_denominator_mismatch")
        associated_claim_ids = tuple(
            sorted(
                {
                    claim_id
                    for row in self.ordered_dependency_claim_associations
                    for claim_id in row.ordered_claim_ids
                }
            )
        )
        if associated_claim_ids != self.ordered_claim_ids:
            raise ValueError("claim_dependency_association_claim_denominator_mismatch")
        return self


class ClaimDependencyFieldRule(_StrictFrozenModel):
    """One data-owned path used to derive Claim dependency membership."""

    field_path: str = Field(min_length=1)
    dependency_kind: str = Field(min_length=1)
    value_kind: Literal["string", "artifact_id"]


class ClaimDependencyFieldRegistry(_StrictFrozenModel):
    """Complete content-bound dependency-path registry for ``ClaimRecord``."""

    schema_version: Literal["polisyos.gy.claim-dependency-field-registry.v1"]
    model: Literal["polisyos.scientist.evidence.claims.models.ClaimRecord"]
    fields: tuple[ClaimDependencyFieldRule, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _paths_are_canonical_and_unique(self) -> ClaimDependencyFieldRegistry:
        paths = self.declared_paths
        if paths != tuple(sorted(paths)) or len(paths) != len(set(paths)):
            raise ValueError("claim_dependency_registry_paths_not_canonical_unique")
        return self

    @property
    def declared_paths(self) -> tuple[str, ...]:
        """Return the exact ordered field-path denominator."""

        return tuple(row.field_path for row in self.fields)

    @classmethod
    def from_path(cls, source: Path) -> ClaimDependencyFieldRegistry:
        """Load a strict registry from exact tracked bytes."""

        return cls.model_validate_json(source.read_bytes())

    @staticmethod
    def derive_model_paths() -> tuple[str, ...]:
        """Derive the complete dependency-bearing path set from Claim models."""

        from polisyos.scientist.evidence.claims.models import ClaimRecord

        return tuple(sorted(_derive_dependency_paths(ClaimRecord)))


_DEPENDENCY_REGISTRY_NAME = "layer3_gy_claim_dependency_field_registry.json"
# Pin the policy-design-case-layer3-gy-substrate-source-registries custody binding.
_DEFAULT_DEPENDENCY_REGISTRY_CONTENT_HASH: Digest = (
    "sha256:1bdc2e1005b5ee2fc78cda31353b78dfe5447704445bb3238eb072cca1300deb"
)


def _packaged_dependency_registry_path() -> Traversable:
    return files("polisyos.scientist.evidence.claims").joinpath(
        "_resources", _DEPENDENCY_REGISTRY_NAME
    )


def _load_dependency_registry(
    source: Traversable, *, expected_content_hash: Digest | None
) -> tuple[bytes, ClaimDependencyFieldRegistry]:
    try:
        raw = source.read_bytes()
    except FileNotFoundError as error:
        raise ValueError("claim_dependency_registry_missing") from error
    if expected_content_hash is not None and _raw_content_hash(raw) != expected_content_hash:
        raise ValueError("claim_dependency_registry_content_mismatch")
    registry = ClaimDependencyFieldRegistry.model_validate_json(raw)
    if registry.declared_paths != registry.derive_model_paths():
        raise ValueError("claim_dependency_registry_schema_mismatch")
    return raw, registry


def _default_dependency_registry_path() -> Traversable:
    """Resolve and verify the governed resource in the current package topology."""
    claim_dir = Path(__file__).resolve().parent
    product_root = claim_dir.parents[4]
    source_anchor = product_root / "src" / "polisyos" / "scientist" / "evidence" / "claims"
    if claim_dir == source_anchor and (product_root / "pyproject.toml").is_file():
        source = product_root / "architecture" / "policy_design_case" / _DEPENDENCY_REGISTRY_NAME
    else:
        source = _packaged_dependency_registry_path()
    _load_dependency_registry(
        source, expected_content_hash=_DEFAULT_DEPENDENCY_REGISTRY_CONTENT_HASH
    )
    return source


class ClaimDependencyDenominatorReceipt(_StrictFrozenModel):
    """Content-bound mapping from an epoch batch denominator to Claim ids."""

    schema_version: Literal["polisyos.claim-ledger.dependency-denominator.v1"] = (
        "polisyos.claim-ledger.dependency-denominator.v1"
    )
    registry_ref: ArtifactRef
    registry_content_hash: Digest
    claim_schema_content_hash: Digest
    ledger_artifact_ref: ArtifactRef
    ledger_raw_cas_hash: Digest
    batch_dependency_denominator_ref: Digest
    requested_dependency_keys: tuple[str, ...]
    declared_path_count: int = Field(ge=0)
    observed_path_count: int = Field(ge=0)
    ordered_dependency_rows: tuple[ClaimDependencyDenominatorRow, ...]
    ordered_affected_claim_ids: tuple[str, ...]
    denominator_hash: Digest
    predicate_class: Literal["independently_reconciled"] = "independently_reconciled"

    @model_validator(mode="after")
    def _dependency_rows_are_complete_and_unique(self) -> ClaimDependencyDenominatorReceipt:
        if self.declared_path_count != self.observed_path_count:
            raise ValueError("claim_target_denominator_unresolved")
        if self.declared_path_count != len(self.ordered_dependency_rows):
            raise ValueError("claim_dependency_path_count_mismatch")
        paths = tuple(row.field_path for row in self.ordered_dependency_rows)
        if paths != tuple(sorted(paths)) or len(paths) != len(set(paths)):
            raise ValueError("claim_dependency_paths_not_canonical_unique")
        if len(self.requested_dependency_keys) != len(set(self.requested_dependency_keys)):
            raise ValueError("claim_dependency_request_not_canonical_unique")
        if self.ordered_affected_claim_ids != tuple(sorted(set(self.ordered_affected_claim_ids))):
            raise ValueError("claim_dependency_affected_ids_not_canonical_unique")
        if self.denominator_hash != c4_semantic_digest(
            "claim_dependency_denominator",
            self,
        ):
            raise ValueError("claim_dependency_denominator_hash_mismatch")
        return self

    def unresolved_requested_dependency_keys(self) -> tuple[str, ...]:
        """Return requested keys absent from the complete observed mapping."""

        observed = {
            dependency
            for row in self.ordered_dependency_rows
            for dependency in row.ordered_dependency_refs
        }
        return tuple(key for key in self.requested_dependency_keys if key not in observed)


class ClaimBridgePendingStatement(_StrictFrozenModel):
    """Durable freeze between Decision Validity completion and Claim head advance."""

    schema_version: Literal["polisyos.claim-ledger.bridge-pending.v1"] = (
        "polisyos.claim-ledger.bridge-pending.v1"
    )
    batch_receipt_ref: ArtifactRef
    batch_receipt_content_hash: Digest
    decision_packet_ref: ArtifactRef
    decision_packet_content_hash: Digest
    requested_query_context_ref: Digest
    target_mapping_ref: ArtifactRef
    target_mapping_content_hash: Digest
    ordered_affected_claim_ids: tuple[str, ...]
    expected_head_ref: ArtifactRef | None
    mapping_status: Literal["resolved", "unresolved"]
    limitation_code: Literal["claim_target_denominator_unresolved"] | None

    @model_validator(mode="after")
    def _mapping_status_is_total(self) -> ClaimBridgePendingStatement:
        if self.ordered_affected_claim_ids != tuple(sorted(set(self.ordered_affected_claim_ids))):
            raise ValueError("claim_pending_affected_ids_not_canonical_unique")
        if self.mapping_status == "resolved" and self.limitation_code is not None:
            raise ValueError("claim_pending_resolved_limitation_present")
        if self.mapping_status == "unresolved" and self.limitation_code is None:
            raise ValueError("claim_pending_unresolved_limitation_missing")
        if self.mapping_status == "unresolved" and self.ordered_affected_claim_ids:
            raise ValueError("claim_pending_unresolved_has_targets")
        return self


class PersistedClaimBridgePending(_StrictFrozenModel):
    """Persisted pending-freeze handle."""

    pending_ref: ArtifactRef
    pending_content_hash: Digest
    statement: ClaimBridgePendingStatement


class ClaimBridgePendingProjection(_StrictFrozenModel):
    """Owner-derived pending view; immutable receipts, not a mutable flag, are truth."""

    active_pendings: tuple[PersistedClaimBridgePending, ...] = ()
    unmaterialized_batch_receipt_refs: tuple[ArtifactRef, ...] = ()
    epoch_pending_batch_ids: tuple[str, ...] = ()
    ordered_affected_claim_ids: tuple[str, ...] = ()
    unresolved_mapping: bool = False
    completed_batch_denominator_established: bool

    @model_validator(mode="after")
    def _projection_is_canonical(self) -> ClaimBridgePendingProjection:
        pending_ids = tuple(str(row.pending_ref.artifact_id) for row in self.active_pendings)
        batch_ids = tuple(str(row.artifact_id) for row in self.unmaterialized_batch_receipt_refs)
        if pending_ids != tuple(sorted(set(pending_ids))):
            raise ValueError("claim_pending_projection_refs_not_canonical_unique")
        if batch_ids != tuple(sorted(set(batch_ids))):
            raise ValueError("claim_pending_projection_batches_not_canonical_unique")
        if self.epoch_pending_batch_ids != tuple(sorted(set(self.epoch_pending_batch_ids))):
            raise ValueError("claim_pending_projection_epoch_batches_not_canonical_unique")
        if self.epoch_pending_batch_ids and not self.unresolved_mapping:
            raise ValueError("claim_pending_projection_epoch_batches_not_limited")
        if self.ordered_affected_claim_ids != tuple(sorted(set(self.ordered_affected_claim_ids))):
            raise ValueError("claim_pending_projection_claim_ids_not_canonical_unique")
        if not self.completed_batch_denominator_established and not self.unresolved_mapping:
            raise ValueError("claim_pending_projection_unknown_denominator_not_limited")
        return self


@dataclass(frozen=True, slots=True)
class _VerifiedCompletedEpochValidityBatch:
    """Sealed completed-batch evidence passed only to the Claim owner."""

    evidence: PersistedEpochValidityBatchEvidence
    targets: tuple[EpochValidityBatchTarget, ...]
    dependency_denominator: ClaimDependencyDenominatorReceipt | None
    target_mapping_ref: ArtifactRef
    target_mapping_content_hash: Digest
    mapping_status: Literal["resolved", "unresolved"]


def _persist_claim_bridge_pending(
    *,
    store: ArtifactStore,
    statement: ClaimBridgePendingStatement,
) -> PersistedClaimBridgePending:
    """Persist and read back the exact pre-Claim-advance freeze."""

    pending_ref, pending_content_hash = _persist_profiled_statement(
        store=store,
        record="claim_bridge_pending",
        value=statement,
    )
    reloaded = _read_profiled_statement(
        store=store,
        record="claim_bridge_pending",
        ref=pending_ref,
        model=ClaimBridgePendingStatement,
    )
    if reloaded != statement:
        raise ValueError("claim_bridge_pending_readback_mismatch")
    return PersistedClaimBridgePending(
        pending_ref=pending_ref,
        pending_content_hash=pending_content_hash,
        statement=statement,
    )


class ClaimLifecycleBridgeResultStatement(_StrictFrozenModel):
    """Pre-head persisted result; it deliberately carries no new-head ref."""

    schema_version: Literal["polisyos.claim-ledger.bridge-result.v1"] = (
        "polisyos.claim-ledger.bridge-result.v1"
    )
    owner_key: ClaimLedgerOwnerKey
    batch_receipt_ref: ArtifactRef
    batch_receipt_content_hash: Digest
    decision_packet_ref: ArtifactRef
    decision_packet_content_hash: Digest
    requested_query_context_ref: Digest
    pending_ref: ArtifactRef
    pending_content_hash: Digest
    dependency_denominator_ref: ArtifactRef
    dependency_denominator_content_hash: Digest
    lifecycle_result_ref: ArtifactRef
    lifecycle_result_content_hash: Digest
    prior_ledger_ref: ArtifactRef
    prior_ledger_content_hash: Digest
    next_ledger_ref: ArtifactRef
    next_ledger_content_hash: Digest
    ordered_affected_claim_ids: tuple[str, ...]
    predicate_class: Literal["independently_reconciled"] = "independently_reconciled"


class PersistedClaimLifecycleBridgeResult(_StrictFrozenModel):
    """Persisted pre-head bridge result."""

    bridge_result_ref: ArtifactRef
    bridge_result_content_hash: Digest
    statement: ClaimLifecycleBridgeResultStatement


class ClaimLifecycleBridgeAdvanced(_StrictFrozenModel):
    """Positive bridge composition of a pre-head result and durable head advance."""

    result_kind: Literal["advanced"] = "advanced"
    bridge_result: PersistedClaimLifecycleBridgeResult
    head_advance: ClaimLedgerHeadAdvanced


class ClaimLifecycleBridgeNonReceipt(_StrictFrozenModel):
    """Typed negative that retains the exact pending freeze."""

    result_kind: Literal["non_receipt"] = "non_receipt"
    code: Literal[
        "claim_ledger_owner_not_established",
        "claim_target_denominator_unresolved",
        "claim_head_absent",
        "claim_head_conflict",
        "claim_batch_evidence_rejected",
        "claim_source_rights_unavailable",
        "claim_epoch_snapshot_unavailable",
    ]
    pending: PersistedClaimBridgePending | None = None
    decisive_evidence_refs: tuple[ArtifactRef, ...] = ()


ClaimLifecycleBridgeAuthorityResult = Annotated[
    ClaimLifecycleBridgeAdvanced | ClaimLifecycleBridgeNonReceipt,
    Field(discriminator="result_kind"),
]


def _extract_dependency_values(
    value: object,
    field_path: str,
    *,
    value_kind: Literal["string", "artifact_id"],
) -> tuple[str, ...]:
    current: list[object] = [value]
    for raw_segment in field_path.split("."):
        is_many = raw_segment.endswith("[]")
        segment = raw_segment[:-2] if is_many else raw_segment
        following: list[object] = []
        for item in current:
            if isinstance(item, BaseModel):
                resolved = getattr(item, segment)
            elif isinstance(item, dict):
                resolved = item.get(segment)
            else:
                raise ValueError("claim_dependency_registry_path_unreadable")
            if resolved is None:
                continue
            if is_many:
                if not isinstance(resolved, (list, tuple)):
                    raise ValueError("claim_dependency_registry_path_not_repeated")
                following.extend(resolved)
            else:
                following.append(resolved)
        current = following
    if value_kind == "artifact_id":
        artifact_id_type = artifacts.ArtifactID
        artifact_ids: set[str] = set()
        for item in current:
            if not type.__subclasscheck__(artifact_id_type, type(item)):
                raise ValueError("claim_dependency_artifact_id_type_mismatch")
            artifact_id, _, _ = artifacts.artifact_reference_parts(
                cast("artifacts.ArtifactID", item)
            )
            artifact_ids.add(artifact_id.root)
        return tuple(sorted(artifact_ids))
    if any(not isinstance(item, str) for item in current):
        raise ValueError("claim_dependency_string_type_mismatch")
    return tuple(sorted({str(item) for item in current}))


@dataclass(frozen=True, slots=True)
class ClaimDependencyDenominatorResolver:
    """Reconcile the tracked dependency registry to exact Claim bytes."""

    store: ArtifactStore
    registry_path: Traversable
    expected_registry_content_hash: Digest | None = None

    def persist_registry(self) -> tuple[ArtifactRef, Digest]:
        """Persist the exact tracked registry after schema reconciliation."""

        registry_raw, registry = _load_dependency_registry(
            self.registry_path, expected_content_hash=self.expected_registry_content_hash
        )
        return self._persist_registry(registry_raw, registry)

    def _persist_registry(
        self, registry_raw: bytes, registry: ClaimDependencyFieldRegistry
    ) -> tuple[ArtifactRef, Digest]:
        registry_ref = self.store.put_bytes(
            registry_raw,
            ArtifactWriteOptions(
                kind="architecture.gy.claim_dependency_field_registry",
                media_type="application/json",
                schema=artifacts.SchemaInfo(
                    name=registry.schema_version,
                    version="1",
                ),
            ),
        )
        return registry_ref, _raw_content_hash(registry_raw)

    def resolve(
        self,
        *,
        ledger_artifact_ref: ArtifactRef,
        batch_dependency_denominator_ref: Digest,
        requested_dependency_keys: tuple[str, ...],
    ) -> (
        tuple[ClaimDependencyDenominatorReceipt, ArtifactRef, Digest]
        | ClaimLifecycleBridgeNonReceipt
    ):
        """Persist the complete mapping or return the one fail-closed terminal."""
        from polisyos.core.artifacts import load_core_json_artifact
        from polisyos.scientist.evidence.claims.audit import (
            CLAIM_LEDGER_V2_KIND,
            CLAIM_LEDGER_V2_SCHEMA_NAME,
            CLAIM_LEDGER_V2_SCHEMA_VERSION,
        )
        from polisyos.scientist.evidence.claims.ledger import (
            CLAIM_LEDGER_KIND,
            CLAIM_LEDGER_SCHEMA_NAME,
            CLAIM_LEDGER_SCHEMA_VERSION,
        )
        from polisyos.scientist.evidence.claims.lifecycle import AppendOnlyClaimLedger
        from polisyos.scientist.evidence.claims.models import ClaimLedger, ClaimRecord

        try:
            registry_raw, registry = _load_dependency_registry(
                self.registry_path, expected_content_hash=self.expected_registry_content_hash
            )
            registry_ref, registry_content_hash = self._persist_registry(registry_raw, registry)
            if not requested_dependency_keys or requested_dependency_keys != tuple(
                dict.fromkeys(requested_dependency_keys)
            ):
                raise ValueError("claim_dependency_request_not_canonical_unique")
            ledger_raw = self.store.get_bytes(ledger_artifact_ref)
            ledger_report = self.store.verify(ledger_artifact_ref)
            ledger_manifest = self.store.get_manifest(ledger_artifact_ref)
            if (
                not ledger_report.ok
                or _raw_content_hash(ledger_raw) != str(ledger_artifact_ref.artifact_id)
                or ledger_artifact_ref.kind != ledger_manifest.kind
                or ledger_artifact_ref.media_type != ledger_manifest.media_type
            ):
                raise ValueError("claim_dependency_ledger_content_mismatch")
            payload = load_core_json_artifact(
                self.store, ledger_artifact_ref, raw_payload_bytes=ledger_raw
            )
            if ledger_manifest.kind == CLAIM_LEDGER_V2_KIND:
                if ledger_manifest.artifact_schema != artifacts.SchemaInfo(
                    name=CLAIM_LEDGER_V2_SCHEMA_NAME,
                    version=CLAIM_LEDGER_V2_SCHEMA_VERSION,
                ):
                    raise ValueError("claim_dependency_ledger_profile_mismatch")
                ledger = AppendOnlyClaimLedger.model_validate(payload)
                claims = tuple(ledger.current_claims)
            elif ledger_manifest.kind == CLAIM_LEDGER_KIND:
                if ledger_manifest.artifact_schema != artifacts.SchemaInfo(
                    name=CLAIM_LEDGER_SCHEMA_NAME,
                    version=CLAIM_LEDGER_SCHEMA_VERSION,
                ):
                    raise ValueError("claim_dependency_ledger_profile_mismatch")
                ledger = ClaimLedger.model_validate(payload)
                claims = tuple(ledger.claims)
            else:
                raise ValueError("claim_dependency_ledger_profile_mismatch")
            if any(not isinstance(claim, ClaimRecord) for claim in claims):
                raise ValueError("claim_dependency_claim_type_mismatch")

            requested = set(requested_dependency_keys)
            affected: set[str] = set()
            rows: list[ClaimDependencyDenominatorRow] = []
            for rule in registry.fields:
                dependencies: set[str] = set()
                row_claims: set[str] = set()
                claims_by_dependency: dict[str, set[str]] = {}
                for claim in claims:
                    values = set(
                        _extract_dependency_values(
                            claim,
                            rule.field_path,
                            value_kind=rule.value_kind,
                        )
                    )
                    dependencies.update(values)
                    for dependency in values:
                        claims_by_dependency.setdefault(dependency, set()).add(claim.claim_id)
                    if values:
                        row_claims.add(claim.claim_id)
                    if values.intersection(requested):
                        affected.add(claim.claim_id)
                rows.append(
                    ClaimDependencyDenominatorRow(
                        field_path=rule.field_path,
                        dependency_kind=rule.dependency_kind,
                        ordered_dependency_refs=tuple(sorted(dependencies)),
                        ordered_claim_ids=tuple(sorted(row_claims)),
                        ordered_dependency_claim_associations=tuple(
                            ClaimDependencyClaimAssociation(
                                dependency_ref=dependency,
                                ordered_claim_ids=tuple(sorted(claims_by_dependency[dependency])),
                            )
                            for dependency in sorted(claims_by_dependency)
                        ),
                    )
                )
            schema_raw = to_canonical_bytes(
                ClaimRecord.model_json_schema(mode="validation"),
                CHRONOLOGY_CANON_SPEC,
            )
            draft: dict[str, object] = {
                "schema_version": "polisyos.claim-ledger.dependency-denominator.v1",
                "registry_ref": registry_ref.model_dump(mode="json"),
                "registry_content_hash": registry_content_hash,
                "claim_schema_content_hash": _raw_content_hash(schema_raw),
                "ledger_artifact_ref": ledger_artifact_ref.model_dump(mode="json"),
                "ledger_raw_cas_hash": _raw_content_hash(ledger_raw),
                "batch_dependency_denominator_ref": batch_dependency_denominator_ref,
                "requested_dependency_keys": requested_dependency_keys,
                "declared_path_count": len(registry.fields),
                "observed_path_count": len(rows),
                "ordered_dependency_rows": [row.model_dump(mode="json") for row in rows],
                "ordered_affected_claim_ids": tuple(sorted(affected)),
                "denominator_hash": "sha256:" + "0" * 64,
                "predicate_class": "independently_reconciled",
            }
            draft["denominator_hash"] = c4_semantic_digest(
                "claim_dependency_denominator",
                draft,
            )
            receipt = ClaimDependencyDenominatorReceipt.model_validate(draft)
            receipt_ref, receipt_content_hash = _persist_profiled_statement(
                store=self.store,
                record="claim_dependency_denominator",
                value=receipt,
            )
            return receipt, receipt_ref, receipt_content_hash
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLifecycleBridgeNonReceipt(code="claim_target_denominator_unresolved")


class _VerifiedClaimLedgerInitializationPolicy(_StrictFrozenModel):
    """Owner-verifier result; callers cannot construct policy authority from a ref."""

    policy_ref: ArtifactRef
    policy_content_hash: Digest
    claim_owner_ref: str = Field(min_length=1)
    authority_purpose: str = Field(min_length=1)
    verifier_provenance_ref: ArtifactRef
    predicate_class: Literal["independently_reconciled"] = "independently_reconciled"


class ClaimLedgerRootIssuanceEvidence(_StrictFrozenModel):
    """Opaque owner-native issuance evidence bound to basis and admitted policy."""

    evidence_ref: ArtifactRef
    evidence_content_hash: Digest
    basis_ref: ArtifactRef
    basis_content_hash: Digest
    initialization_policy_ref: ArtifactRef
    initialization_policy_content_hash: Digest
    verifier_provenance_ref: ArtifactRef


@runtime_checkable
class ClaimLedgerInitializationPolicyResolver(Protocol):
    """Resolve an independently verified owner policy for exact candidate bytes."""

    def resolve_for(
        self,
        *,
        derivation_input: ClaimLedgerOwnerKeyDerivationInput,
    ) -> _VerifiedClaimLedgerInitializationPolicy | ClaimLedgerIssuanceNonReceipt:
        """Return an admitted policy or the typed institutional negative."""
        ...


@runtime_checkable
class ClaimLedgerRootIssuer(Protocol):
    """Issue opaque owner evidence over one exact root basis and policy."""

    def issue_exact(
        self,
        *,
        basis_ref: ArtifactRef,
        basis_content_hash: Digest,
        policy: _VerifiedClaimLedgerInitializationPolicy,
    ) -> ClaimLedgerRootIssuanceEvidence | ClaimLedgerIssuanceNonReceipt:
        """Return basis-bound issuance evidence without referring to the future root."""
        ...


@runtime_checkable
class ClaimLedgerIssuanceVerifier(Protocol):
    """Verify a root at issuance, then replay only its exact retained receipt."""

    def verify_and_persist_exact(
        self,
        *,
        root_receipt_ref: ArtifactRef,
        expected_owner_key: ClaimLedgerOwnerKey | None = None,
    ) -> VerifiedClaimLedgerIssuance | ClaimLedgerIssuanceNonReceipt:
        """Verify a transition input and persist its issuance receipt."""
        ...

    def verify_retained_exact(
        self,
        *,
        store: ArtifactStore,
        root_receipt_ref: ArtifactRef,
        root_receipt_content_hash: Digest,
        expected_owner_key: ClaimLedgerOwnerKey,
        verifier_receipt_ref: ArtifactRef,
        verifier_receipt_content_hash: Digest,
    ) -> VerifiedClaimLedgerIssuance | ClaimLedgerIssuanceNonReceipt:
        """Read and verify the exact historical receipt without writing artifacts.

        The implementation must bind ``store`` to its appointed runtime store,
        resolve the full selected refs and manifests, and recompute both semantic
        digests and the verifier-provenance join. It must never issue a replacement
        receipt when the retained one is absent or invalid.
        """
        ...


@runtime_checkable
class ClaimLedgerIssuanceEvidenceIndex(Protocol):
    """Owner-appointed lookup for issuance evidence over one legacy ledger."""

    def resolve_for_ledger(
        self,
        *,
        ledger_artifact_ref: ArtifactRef,
    ) -> ArtifactRef | ClaimLedgerHeadResolutionNonReceipt:
        """Return appointed evidence, never store-discovered authority."""
        ...


@dataclass(frozen=True, slots=True)
class NoClaimLedgerInitializationPolicyResolver:
    """Production resolver with no appointed Claim policy authority."""

    def resolve_for(
        self,
        *,
        derivation_input: ClaimLedgerOwnerKeyDerivationInput,
    ) -> ClaimLedgerIssuanceNonReceipt:
        del derivation_input
        return ClaimLedgerIssuanceNonReceipt(
            status="not_established",
            code="claim_root_issuance_not_established",
        )


@dataclass(frozen=True, slots=True)
class NoClaimLedgerIssuanceEvidenceIndex:
    """Negative production index: repository presence does not appoint issuance."""

    def resolve_for_ledger(
        self,
        *,
        ledger_artifact_ref: ArtifactRef,
    ) -> ClaimLedgerHeadResolutionNonReceipt:
        del ledger_artifact_ref
        return ClaimLedgerHeadResolutionNonReceipt(
            status="not_established",
            code="claim_head_issuance_unverified",
        )


def _owner_storage_key(owner_key: ClaimLedgerOwnerKey) -> str:
    raw = to_canonical_bytes(
        owner_key.model_dump(mode="json", exclude_none=False),
        CHRONOLOGY_CANON_SPEC,
    )
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, slots=True)
class _ClaimLedgerMutationPermit:
    """Fieldless capability held only by the concrete Claim owner."""


_CLAIM_LEDGER_MUTATION_PERMIT = _ClaimLedgerMutationPermit()


class _LockedClaimLedgerHeadCAS:
    """Private interprocess CAS for durable current-head pointers."""

    def __init__(
        self,
        *,
        store: ArtifactStore,
        root: Path,
        closure_verifier: Callable[
            [PersistedClaimLedgerHead],
            ClaimLedgerHeadResolutionNonReceipt | None,
        ],
    ) -> None:
        self._store = store
        self._root = root
        self._closure_verifier = closure_verifier

    def resolve(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
    ) -> PersistedClaimLedgerHead | ClaimLedgerHeadResolutionNonReceipt:
        lock = self._lock_path(owner_key)
        self._root.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            current = self._read_pointer(owner_key=owner_key)
            if isinstance(current, PersistedClaimLedgerHead):
                closure_failure = self._closure_failure(current)
                if closure_failure is not None:
                    return closure_failure
            return current
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_head_content_mismatch",
            )
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    def export_locked[Export](
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        formatter: Callable[[PersistedClaimLedgerHead], Export],
        blocking: bool = True,
    ) -> Export | ClaimLedgerHeadResolutionNonReceipt:
        """Format one head/pending snapshot under the same lock as pending writes."""

        self._root.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(
            self._lock_path(owner_key),
            os.O_CREAT | os.O_RDWR | os.O_CLOEXEC,
            0o600,
        )
        locked = False
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                return ClaimLedgerHeadResolutionNonReceipt(
                    status="not_established", code="claim_head_conflict"
                )
            locked = True
            current = self._read_pointer(owner_key=owner_key)
            if not isinstance(current, PersistedClaimLedgerHead):
                return current
            closure_failure = self._closure_failure(current)
            if closure_failure is not None:
                return closure_failure
            return formatter(current)
        except _ClaimSourceRightsUnavailable:
            return ClaimLedgerHeadResolutionNonReceipt(
                status="not_established",
                code="claim_source_rights_unavailable",
            )
        except _ClaimEpochSnapshotUnavailable:
            return ClaimLedgerHeadResolutionNonReceipt(
                status="not_established",
                code="claim_epoch_snapshot_unavailable",
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_head_content_mismatch",
            )
        finally:
            if locked:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    def advance(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        expected_prior_head_ref: ArtifactRef | None,
        new_head: PersistedClaimLedgerHead,
        permit: _ClaimLedgerMutationPermit,
    ) -> ClaimLedgerHeadAdvanceReceipt:
        if permit is not _CLAIM_LEDGER_MUTATION_PERMIT:
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_head_content_mismatch",
            )
        self._root.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(
            self._lock_path(owner_key),
            os.O_CREAT | os.O_RDWR | os.O_CLOEXEC,
            0o600,
        )
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            candidate = self._reload_candidate_head(new_head)
            if isinstance(candidate, ClaimLedgerHeadResolutionNonReceipt):
                return candidate
            closure_failure = self._closure_failure(candidate)
            if closure_failure is not None:
                return closure_failure
            observed = self._read_pointer(owner_key=owner_key, absent_ok=True)
            if (
                isinstance(observed, ClaimLedgerHeadResolutionNonReceipt)
                and observed.code != "claim_head_absent"
            ):
                return observed
            if isinstance(observed, PersistedClaimLedgerHead):
                closure_failure = self._closure_failure(observed)
                if closure_failure is not None:
                    return closure_failure
            observed_ref = (
                observed.head_ref if isinstance(observed, PersistedClaimLedgerHead) else None
            )
            if observed_ref != expected_prior_head_ref:
                if (
                    isinstance(observed, PersistedClaimLedgerHead)
                    and observed.head_ref == new_head.head_ref
                    and observed.head_content_hash == new_head.head_content_hash
                    and new_head.statement.predecessor_head_ref == expected_prior_head_ref
                ):
                    try:
                        return self._readback_advanced(
                            owner_key=owner_key,
                            expected_prior_head_ref=expected_prior_head_ref,
                            new_head=observed,
                        )
                    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
                        return ClaimLedgerHeadResolutionNonReceipt(
                            status="rejected",
                            code="claim_head_content_mismatch",
                        )
                return ClaimLedgerHeadAdvanceConflict(
                    owner_key=owner_key,
                    expected_head_ref=expected_prior_head_ref,
                    observed_head_ref=observed_ref,
                )
            try:
                self._validate_transition(
                    owner_key=owner_key,
                    prior=observed,
                    new_head=new_head,
                )
            except ValueError:
                return ClaimLedgerHeadResolutionNonReceipt(
                    status="rejected",
                    code="claim_head_content_mismatch",
                )
            pointer_raw = self._pointer_bytes(new_head)
            pointer_path = self._pointer_path(owner_key)
            temporary: Path | None = None
            try:
                fd, temporary_name = tempfile.mkstemp(
                    prefix=f".{pointer_path.name}.",
                    suffix=".tmp",
                    dir=self._root,
                )
                temporary = Path(temporary_name)
                try:
                    view = memoryview(pointer_raw)
                    while view:
                        written = os.write(fd, view)
                        if written < 1:
                            raise OSError("claim_head_pointer_short_write")
                        view = view[written:]
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.replace(temporary, pointer_path)
                temporary = None
                directory_fd = os.open(self._root, os.O_RDONLY | os.O_CLOEXEC)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except (KeyError, OSError, RuntimeError, TypeError, ValueError):
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
                return ClaimLedgerHeadResolutionNonReceipt(
                    status="rejected",
                    code="claim_head_content_mismatch",
                )
            reloaded = self._read_pointer(owner_key=owner_key)
            if not isinstance(reloaded, PersistedClaimLedgerHead) or reloaded != new_head:
                return ClaimLedgerHeadResolutionNonReceipt(
                    status="rejected",
                    code="claim_head_content_mismatch",
                )
            closure_failure = self._closure_failure(reloaded)
            if closure_failure is not None:
                return closure_failure
            try:
                return self._readback_advanced(
                    owner_key=owner_key,
                    expected_prior_head_ref=expected_prior_head_ref,
                    new_head=reloaded,
                )
            except (KeyError, OSError, RuntimeError, TypeError, ValueError):
                return ClaimLedgerHeadResolutionNonReceipt(
                    status="rejected",
                    code="claim_head_content_mismatch",
                )
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    def freeze_pending(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        permit: _ClaimLedgerMutationPermit,
        persist_pending: Callable[
            [PersistedClaimLedgerHead],
            PersistedClaimBridgePending,
        ],
    ) -> (
        tuple[PersistedClaimLedgerHead, PersistedClaimBridgePending]
        | ClaimLedgerHeadResolutionNonReceipt
    ):
        """Bind pending evidence to the exact closed predecessor under its lock."""

        if permit is not _CLAIM_LEDGER_MUTATION_PERMIT:
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_head_content_mismatch",
            )
        self._root.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(
            self._lock_path(owner_key),
            os.O_CREAT | os.O_RDWR | os.O_CLOEXEC,
            0o600,
        )
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            current = self._read_pointer(owner_key=owner_key)
            if not isinstance(current, PersistedClaimLedgerHead):
                return current
            closure_failure = self._closure_failure(current)
            if closure_failure is not None:
                return closure_failure
            pending = persist_pending(current)
            reloaded = _read_profiled_statement(
                store=self._store,
                record="claim_bridge_pending",
                ref=pending.pending_ref,
                model=ClaimBridgePendingStatement,
            )
            if (
                not isinstance(reloaded, ClaimBridgePendingStatement)
                or reloaded != pending.statement
                or reloaded.expected_head_ref != current.head_ref
                or c4_semantic_digest("claim_bridge_pending", reloaded)
                != pending.pending_content_hash
            ):
                raise ValueError("claim_bridge_pending_freeze_mismatch")
            return current, pending
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_head_content_mismatch",
            )
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    def readback_existing_current(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        expected_bridge_result_ref: ArtifactRef,
    ) -> ClaimLedgerHeadAdvanceReceipt:
        """Emit a fresh readback for an idempotent retry already in current history."""

        self._root.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(
            self._lock_path(owner_key),
            os.O_CREAT | os.O_RDWR | os.O_CLOEXEC,
            0o600,
        )
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            current = self._read_pointer(owner_key=owner_key)
            if not isinstance(current, PersistedClaimLedgerHead):
                return current
            closure_failure = self._closure_failure(current)
            if closure_failure is not None:
                return closure_failure
            if expected_bridge_result_ref not in current.statement.bridge_result_refs:
                return ClaimLedgerHeadAdvanceConflict(
                    owner_key=owner_key,
                    expected_head_ref=current.statement.predecessor_head_ref,
                    observed_head_ref=current.head_ref,
                )
            return self._readback_advanced(
                owner_key=owner_key,
                expected_prior_head_ref=current.statement.predecessor_head_ref,
                new_head=current,
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_head_content_mismatch",
            )
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    def _reload_candidate_head(
        self,
        candidate: PersistedClaimLedgerHead,
    ) -> PersistedClaimLedgerHead | ClaimLedgerHeadResolutionNonReceipt:
        try:
            parsed = _read_profiled_statement(
                store=self._store,
                record="claim_ledger_head",
                ref=candidate.head_ref,
                model=ClaimLedgerHeadStatement,
            )
            if not isinstance(parsed, ClaimLedgerHeadStatement):
                raise ValueError("claim_head_statement_type_mismatch")
            if (
                parsed != candidate.statement
                or c4_semantic_digest("claim_ledger_head", parsed) != candidate.head_content_hash
            ):
                raise ValueError("claim_head_candidate_binding_mismatch")
            return candidate
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_head_content_mismatch",
            )

    def _closure_failure(
        self,
        head: PersistedClaimLedgerHead,
    ) -> ClaimLedgerHeadResolutionNonReceipt | None:
        try:
            return self._closure_verifier(head)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_head_content_mismatch",
            )

    def _readback_advanced(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        expected_prior_head_ref: ArtifactRef | None,
        new_head: PersistedClaimLedgerHead,
    ) -> ClaimLedgerHeadAdvanced:
        pointer_raw = self._pointer_path(owner_key).read_bytes()
        pointer_hash = _raw_content_hash(pointer_raw)
        statement = ClaimLedgerHeadReadbackStatement(
            owner_key=owner_key,
            root_identity=new_head.statement.root_identity,
            expected_prior_head_ref=expected_prior_head_ref,
            observed_head_ref=new_head.head_ref,
            observed_head_content_hash=new_head.head_content_hash,
            observed_generation=new_head.statement.generation,
            durable_pointer_content_hash=pointer_hash,
        )
        readback_ref, _ = _persist_profiled_statement(
            store=self._store,
            record="claim_ledger_head_readback",
            value=statement,
        )
        return ClaimLedgerHeadAdvanced(
            owner_key=owner_key,
            root_identity=new_head.statement.root_identity,
            prior_head_ref=expected_prior_head_ref,
            new_head=new_head,
            durable_pointer_content_hash=pointer_hash,
            readback_receipt_ref=readback_ref,
        )

    def _validate_transition(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        prior: PersistedClaimLedgerHead | ClaimLedgerHeadResolutionNonReceipt,
        new_head: PersistedClaimLedgerHead,
    ) -> None:
        statement = new_head.statement
        if statement.owner_key != owner_key:
            raise ValueError("claim_head_owner_key_mismatch")
        if isinstance(prior, ClaimLedgerHeadResolutionNonReceipt):
            if statement.generation != 0 or statement.predecessor_head_ref is not None:
                raise ValueError("claim_head_initial_generation_invalid")
            return
        prior_statement = prior.statement
        if (
            statement.generation != prior_statement.generation + 1
            or statement.predecessor_head_ref != prior.head_ref
        ):
            raise ValueError("claim_head_generation_or_predecessor_mismatch")
        if (
            statement.owner_key != prior_statement.owner_key
            or statement.root_identity != prior_statement.root_identity
            or statement.root_receipt_ref != prior_statement.root_receipt_ref
            or statement.root_receipt_content_hash != prior_statement.root_receipt_content_hash
            or statement.issuance_verifier_receipt_ref
            != prior_statement.issuance_verifier_receipt_ref
            or statement.issuance_verifier_receipt_content_hash
            != prior_statement.issuance_verifier_receipt_content_hash
        ):
            raise ValueError("claim_head_root_or_issuance_changed")

    def _read_pointer(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        absent_ok: bool = False,
    ) -> PersistedClaimLedgerHead | ClaimLedgerHeadResolutionNonReceipt:
        pointer = self._pointer_path(owner_key)
        if not pointer.exists():
            if absent_ok:
                return ClaimLedgerHeadResolutionNonReceipt(
                    status="not_established",
                    code="claim_head_absent",
                )
            return ClaimLedgerHeadResolutionNonReceipt(
                status="not_established",
                code="claim_head_absent",
            )
        try:
            payload = json.loads(pointer.read_text(encoding="utf-8"))
            head_ref = ArtifactRef.model_validate(payload["head_ref"])
            head_hash = str(payload["head_content_hash"])
            parsed = _read_profiled_statement(
                store=self._store,
                record="claim_ledger_head",
                ref=head_ref,
                model=ClaimLedgerHeadStatement,
            )
            if not isinstance(parsed, ClaimLedgerHeadStatement):
                raise ValueError("claim_head_statement_type_mismatch")
            if (
                parsed.owner_key != owner_key
                or c4_semantic_digest("claim_ledger_head", parsed) != head_hash
                or int(payload["generation"]) != parsed.generation
                or str(payload["root_identity"]) != parsed.root_identity
            ):
                raise ValueError("claim_head_pointer_binding_mismatch")
            return PersistedClaimLedgerHead(
                head_ref=head_ref,
                head_content_hash=head_hash,
                statement=parsed,
            )
        except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_head_content_mismatch",
            )

    def _pointer_bytes(self, head: PersistedClaimLedgerHead) -> bytes:
        return to_canonical_bytes(
            {
                "head_ref": head.head_ref.model_dump(mode="json"),
                "head_content_hash": head.head_content_hash,
                "generation": head.statement.generation,
                "root_identity": head.statement.root_identity,
            },
            CHRONOLOGY_CANON_SPEC,
        )

    def _pointer_path(self, owner_key: ClaimLedgerOwnerKey) -> Path:
        return self._root / f"{_owner_storage_key(owner_key)}.json"

    def _lock_path(self, owner_key: ClaimLedgerOwnerKey) -> Path:
        return self._root / f"{_owner_storage_key(owner_key)}.lock"


@runtime_checkable
class DecisionPacketRootRepository(Protocol):
    """Canonical packet owner walk for the Claim root denominator."""

    def resolve_owner_snapshot(self) -> DecisionPacketRootSnapshot:
        """Persist and return the complete owner snapshot."""
        ...


@runtime_checkable
class ArtifactStoreClaimRootWalk(Protocol):
    """Independent artifact-store walk over packet-to-ledger rows."""

    def enumerate_independently(self) -> tuple[DecisionPacketRootRow, ...]:
        """Return canonical rows without consuming the owner snapshot."""
        ...


def _claim_ledger_ref_from_packet_payload(payload: object) -> ArtifactRef | None:
    if not isinstance(payload, dict):
        return None
    raw = payload.get("claim_ledger_v2_ref")
    ledger_kind = "scientist.claim_ledger_v2"
    if raw is None:
        artifacts_payload = payload.get("artifacts")
        if isinstance(artifacts_payload, dict):
            raw = artifacts_payload.get("claim_ledger_v2_ref")
    if raw is None:
        raw = payload.get("claims_ref")
        ledger_kind = "scientist.claim_ledger"
    if raw is None:
        artifacts_payload = payload.get("artifacts")
        if isinstance(artifacts_payload, dict):
            raw = artifacts_payload.get("claims_ref")
            ledger_kind = "scientist.claim_ledger"
    if isinstance(raw, dict):
        try:
            return ArtifactRef.model_validate(raw)
        except (TypeError, ValueError):
            return None
    if isinstance(raw, str) and raw.startswith("sha256:"):
        return ArtifactRef(
            artifact_id=raw,
            kind=ledger_kind,
            media_type="application/json",
        )
    return None


def _packet_root_row(
    *, store: ArtifactStore, packet_ref: ArtifactRef
) -> DecisionPacketRootRow | None:
    raw = _read_exact_artifact(
        store=store,
        ref=packet_ref,
        expected_kind="scientist.decision_packet",
        expected_media_type="application/json",
    )
    ledger_ref = _claim_ledger_ref_from_packet_payload(from_canonical_bytes(raw))
    if ledger_ref is None:
        return None
    ledger_raw = _load_exact_claim_ledger_bytes(store=store, ref=ledger_ref)
    return DecisionPacketRootRow(
        decision_packet_ref=packet_ref,
        decision_packet_content_hash=_raw_content_hash(raw),
        ledger_artifact_ref=ledger_ref,
        ledger_raw_cas_hash=_raw_content_hash(ledger_raw),
    )


def _independent_packet_root_row(
    *,
    store: ArtifactStore,
    packet_ref: ArtifactRef,
) -> DecisionPacketRootRow | None:
    """Reparse one packet without consuming the owner repository's projection."""

    raw = _read_exact_artifact(
        store=store,
        ref=packet_ref,
        expected_kind="scientist.decision_packet",
        expected_media_type="application/json",
    )
    payload = from_canonical_bytes(raw)
    if not isinstance(payload, dict):
        return None
    packet_artifacts = payload.get("artifacts")
    nested = packet_artifacts if isinstance(packet_artifacts, dict) else {}
    selected: tuple[object | None, str] = (
        payload.get("claim_ledger_v2_ref"),
        "scientist.claim_ledger_v2",
    )
    if selected[0] is None:
        selected = (nested.get("claim_ledger_v2_ref"), "scientist.claim_ledger_v2")
    if selected[0] is None:
        selected = (payload.get("claims_ref"), "scientist.claim_ledger")
    if selected[0] is None:
        selected = (nested.get("claims_ref"), "scientist.claim_ledger")
    raw_ledger_ref, expected_kind = selected
    if raw_ledger_ref is None:
        return None
    if isinstance(raw_ledger_ref, dict):
        ledger_ref = ArtifactRef.model_validate(raw_ledger_ref)
    elif isinstance(raw_ledger_ref, str) and raw_ledger_ref.startswith("sha256:"):
        ledger_ref = ArtifactRef(
            artifact_id=raw_ledger_ref,
            kind=expected_kind,
            media_type="application/json",
        )
    else:
        raise ValueError("claim_root_independent_ledger_ref_invalid")
    ledger_raw = _load_exact_claim_ledger_bytes(store=store, ref=ledger_ref)
    return DecisionPacketRootRow(
        decision_packet_ref=packet_ref,
        decision_packet_content_hash=_raw_content_hash(raw),
        ledger_artifact_ref=ledger_ref,
        ledger_raw_cas_hash=_raw_content_hash(ledger_raw),
    )


def _load_exact_claim_ledger_bytes(
    *,
    store: ArtifactStore,
    ref: ArtifactRef,
) -> bytes:
    """Verify one v1/v2 Claim artifact through its native exact-profile loader."""

    from polisyos.scientist.evidence.claims.audit import (
        CLAIM_LEDGER_V2_KIND,
        _load_append_only_claim_ledger,
    )
    from polisyos.scientist.evidence.claims.ledger import (
        CLAIM_LEDGER_KIND,
        _load_claim_ledger,
    )

    if ref.kind == CLAIM_LEDGER_V2_KIND:
        _load_append_only_claim_ledger(store, ref)
    elif ref.kind == CLAIM_LEDGER_KIND:
        _load_claim_ledger(store, ref)
    else:
        raise ValueError("claim_root_ledger_profile_mismatch")
    return store.get_bytes(ref)


def _resolve_decision_packet_claim_ledger(
    *,
    store: ArtifactStore,
    packet_ref: ArtifactRef,
) -> DecisionPacketRootRow:
    """Reload one packet and return its exact Claim-ledger binding."""

    row = _packet_root_row(store=store, packet_ref=packet_ref)
    if row is None:
        raise ValueError("claim_root_packet_ledger_binding_missing")
    return row


def _root_census_packet_ref(
    manifest: artifacts.ArtifactManifest,
    selected_packet_ref: ArtifactRef | None,
) -> ArtifactRef:
    """Pin the requested census member to the observed default manifest profile."""

    if selected_packet_ref is not None and manifest.artifact_id == selected_packet_ref.artifact_id:
        selected_default = artifacts.artifact_ref_for_manifest(manifest)
        if selected_default != selected_packet_ref:
            raise _ClaimRootSelectedPacketViewNotEstablished(
                "claim_root_selected_packet_view_not_established"
            )
        return selected_default
    return ArtifactRef(
        artifact_id=manifest.artifact_id,
        kind=manifest.kind,
        media_type=manifest.media_type,
    )


def _claim_root_manifest_inventory_store(
    store: object,
) -> _ClaimRootManifestInventoryStore | None:
    """Resolve a raw stock store or its exact registered runtime CAS port."""
    if type(store) is artifacts.FileSystemCAS:
        return cast("_ClaimRootManifestInventoryStore", store)
    try:
        port = artifacts._registered_runtime_cas_port_for(store)
    except ValueError as exc:
        raise ValueError("claim_root_guard_binding_not_established") from exc
    if port is None:
        return None
    return cast("_ClaimRootManifestInventoryStore", port)


class _ClaimRootManifestInventoryStore(Protocol):
    """Exact stock or runtime-guarded store operations used by the root census."""

    def ownership_scope_evidence(self) -> dict[str, object]: ...

    def ownership_evidence(self) -> dict[str, object]: ...

    def has_scoped_read_owner(self, *, tenant_id: str, cell_id: str | None) -> bool: ...

    def manifest_inventory_snapshot(self, *, kind: str) -> CASManifestInventorySnapshot: ...

    def manifest_owned_only_outside_scope(
        self,
        artifact_id: artifacts.ArtifactID,
        *,
        manifest_profile_sha256: str | None,
    ) -> bool: ...


def _packet_census_is_scoped(store: _ClaimRootManifestInventoryStore) -> bool:
    """Refuse an unscoped walk of a store containing tenant claims."""
    failure = "claim_root_independent_scope_not_established"
    scope = store.ownership_scope_evidence()
    if not scope:
        evidence = store.ownership_evidence()
        if evidence.get("artifact_count") != 0 or evidence.get("blob_reader_claim_count") != 0:
            raise ValueError(failure)
        return False
    tenant, cell = scope.get("tenant_id"), scope.get("cell_id")
    if (
        not isinstance(tenant, str)
        or not tenant
        or (cell is not None and not isinstance(cell, str))
        or not store.has_scoped_read_owner(tenant_id=tenant, cell_id=cell)
    ):
        raise ValueError(failure)
    return True


@dataclass(frozen=True, slots=True)
class ArtifactStoreDecisionPacketRootRepository:
    """Snapshot decision packets selected by each artifact's default manifest.

    A selected manifest view is a typed interpretation of an existing content
    identity. It does not add a root identity to this owner's census. The
    independent walk returns a typed ``not_established`` refusal when it finds
    a packet-selected view over a non-packet default manifest, since this owner
    has no admitted selected-view enumeration capability.
    """

    store: ArtifactStore
    verifier_provenance_ref: ArtifactRef
    inventory_scratch_directory: Path | None = None
    inventory_scratch_max_bytes: int | None = None
    inventory_resource_profile: InventoryResourceProfile | None = None

    def resolve_owner_snapshot(
        self,
        *,
        selected_packet_ref: ArtifactRef | None = None,
    ) -> DecisionPacketRootSnapshot:
        """Read the full census and qualify its requested default member when selected."""

        scoped_store = _claim_root_manifest_inventory_store(self.store)
        if scoped_store is not None:
            _packet_census_is_scoped(scoped_store)
        rows: list[DecisionPacketRootRow] = []

        def inspect_packet(artifact_id: artifacts.ArtifactID) -> None:
            manifest = self.store.get_manifest(artifact_id)
            if manifest.kind != "scientist.decision_packet":
                return
            row = _packet_root_row(
                store=self.store,
                packet_ref=_root_census_packet_ref(manifest, selected_packet_ref),
            )
            if row is not None:
                rows.append(row)

        _consume_complete_claim_store_ids(
            self.store,
            inspect_packet,
            scratch_directory=self.inventory_scratch_directory,
            scratch_max_bytes=self.inventory_scratch_max_bytes,
            resource_profile=self.inventory_resource_profile,
            scratch_slot_id=(
                "claim-packet-root-"
                + hashlib.sha256(
                    self.verifier_provenance_ref.model_dump_json().encode()
                ).hexdigest()
            ),
            ordered=True,
        )
        ordered = tuple(
            sorted(
                rows,
                key=lambda row: (
                    ""
                    if row.decision_packet_ref is None
                    else str(row.decision_packet_ref.artifact_id),
                    str(row.ledger_artifact_ref.artifact_id),
                ),
            )
        )
        statement = DecisionPacketRootSnapshotStatement(
            row_count=len(ordered),
            ordered_rows=ordered,
            verifier_provenance_ref=self.verifier_provenance_ref,
        )
        ref, content_hash = _persist_profiled_statement(
            store=self.store,
            record="decision_packet_root_snapshot",
            value=statement,
        )
        return DecisionPacketRootSnapshot(
            snapshot_ref=ref,
            snapshot_content_hash=content_hash,
            statement=statement,
        )


@dataclass(frozen=True, slots=True)
class FilesystemArtifactStoreClaimRootWalk:
    """Reconcile bound default packet roots and detect uncensused packet views.

    The owner repository admits packet membership from the default manifest for
    each content identity. This independent filesystem walk verifies each such
    identity once, validates packet-selected views against the store, and fails
    closed when a selected packet view has no admitted default packet identity.
    It reads only the filesystem root that can be proven to be the supplied
    store's backing root.
    A same-identity packet view with the same kind and media type is not a new
    root; its schema/profile metadata does not change the packet bytes or the
    owner's root membership.
    """

    store: ArtifactStore
    artifact_root: Path

    def _bound_artifact_root(self) -> Path:
        """Return the store's resolved root only when the walk path is identical."""
        try:
            store_root_value = getattr(self.store, "root", None)
            if store_root_value is None:
                raise ValueError("claim_root_filesystem_identity_not_established")
            store_root = Path(store_root_value).resolve(strict=True)
            walk_root = Path(self.artifact_root).resolve(strict=True)
            if (
                not store_root.is_dir()
                or not walk_root.is_dir()
                or not store_root.samefile(walk_root)
            ):
                raise ValueError("claim_root_filesystem_identity_not_established")
            return store_root
        except (OSError, RuntimeError, TypeError, ValueError):
            raise _ClaimRootFilesystemIdentityNotEstablished(
                "claim_root_filesystem_identity_not_established"
            ) from None

    def _scoped_packet_manifests(self, root: Path) -> tuple[str, dict[Path, str]] | None:
        """Bind filesystem eligibility to the current CAS reader, before opening packet bytes."""
        failure = "claim_root_independent_scope_not_established"
        scoped_store = _claim_root_manifest_inventory_store(self.store)
        if scoped_store is None:
            raise ValueError(failure)
        if not _packet_census_is_scoped(scoped_store):
            return None
        inventory = scoped_store.manifest_inventory_snapshot(kind="scientist.decision_packet")
        if inventory.verdict != "pass" or not inventory.owner_generation_sha256:
            raise ValueError(failure)
        paths: dict[Path, str] = {}
        for entry in inventory.entries:
            key = entry.manifest.artifact_id.hex
            suffix = ""
            if isinstance(entry.artifact_ref, ArtifactRef):
                if entry.artifact_ref.manifest_profile_sha256 != entry.manifest_profile_sha256:
                    raise ValueError(failure)
                suffix = ".view." + entry.manifest_profile_sha256.removeprefix("sha256:")
            path = root / key[:2] / key[2:4] / f"{key}{suffix}.manifest.json"
            if path in paths:
                raise ValueError(failure)
            paths[path] = entry.manifest_sha256
        return inventory.owner_generation_sha256, paths

    def enumerate_independently(
        self,
        *,
        selected_packet_ref: ArtifactRef | None = None,
    ) -> tuple[DecisionPacketRootRow, ...]:
        """Walk all stored manifests and qualify the same default member independently."""

        rows: list[DecisionPacketRootRow] = []
        default_packet_ids: set[str] = set()
        selected_packet_view_ids: set[str] = set()
        manifest_root = self._bound_artifact_root() / "artifacts" / "sha256"
        # The directory is shared across cells. Let the verified ownership
        # inventory select eligible views, then independently walk, compare
        # manifest bytes and reparse the packets without the owner projection.
        scoped = self._scoped_packet_manifests(manifest_root)
        remaining = dict(scoped[1]) if scoped is not None else {}
        for manifest_path in sorted(manifest_root.glob("*/*/*.manifest.json")):
            omitted = scoped is not None and manifest_path not in remaining
            try:
                raw = manifest_path.read_bytes()
                if (
                    not omitted
                    and scoped is not None
                    and _raw_content_hash(raw) != remaining.pop(manifest_path)
                ):
                    raise ValueError("claim_root_independent_manifest_digest_mismatch")
                manifest = artifacts.ArtifactManifest.model_validate_json(raw)
            except (OSError, ValueError):
                raise ValueError("claim_root_independent_manifest_unreadable") from None
            artifact_id = manifest.artifact_id
            artifact_id_text = str(artifact_id)
            artifact_directory = manifest_root / artifact_id.hex[:2] / artifact_id.hex[2:4]
            default_manifest_path = artifact_directory / f"{artifact_id.hex}.manifest.json"
            if manifest.kind != "scientist.decision_packet":
                continue
            if omitted:
                # An absent inventory entry is not evidence of foreign ownership.
                # Verify the physical selector separately before skipping its payload.
                profile = None
                if manifest_path != default_manifest_path:
                    profile = artifacts.artifact_manifest_profile_sha256(manifest)
                    selected_path = artifact_directory / (
                        f"{artifact_id.hex}.view.{profile.removeprefix('sha256:')}.manifest.json"
                    )
                    if manifest_path != selected_path:
                        raise ValueError("claim_root_independent_manifest_path_mismatch")
                scoped_store = _claim_root_manifest_inventory_store(self.store)
                if scoped_store is None or not scoped_store.manifest_owned_only_outside_scope(
                    artifact_id, manifest_profile_sha256=profile
                ):
                    raise ValueError("claim_root_independent_scope_not_established")
                continue
            if manifest_path == default_manifest_path:
                default_packet_ids.add(artifact_id_text)
                row = _independent_packet_root_row(
                    store=self.store,
                    packet_ref=_root_census_packet_ref(manifest, selected_packet_ref),
                )
                if row is not None:
                    rows.append(row)
                continue

            view_prefix = f"{artifact_id.hex}.view."
            manifest_suffix = ".manifest.json"
            if (
                manifest_path.parent != artifact_directory
                or not manifest_path.name.startswith(view_prefix)
                or not manifest_path.name.endswith(manifest_suffix)
            ):
                raise ValueError("claim_root_independent_manifest_path_mismatch")
            profile_hex = manifest_path.name[len(view_prefix) : -len(manifest_suffix)]
            profile_ref = ArtifactRef(
                artifact_id=artifact_id,
                kind=manifest.kind,
                media_type=manifest.media_type,
                manifest_profile_sha256=f"sha256:{profile_hex}",
            )
            expected_view_path = artifact_directory / (
                f"{artifact_id.hex}.view.{profile_hex}{manifest_suffix}"
            )
            if manifest_path != expected_view_path:
                raise ValueError("claim_root_independent_manifest_path_mismatch")
            try:
                selected_manifest = self.store.get_manifest(profile_ref)
                selected_raw = self.store.get_bytes(profile_ref)
                selected_report = self.store.verify(profile_ref)
            except (KeyError, OSError, RuntimeError, TypeError, ValueError):
                raise ValueError("claim_root_independent_manifest_view_unreadable") from None
            if (
                selected_manifest != manifest
                or not selected_report.ok
                or _raw_content_hash(selected_raw) != artifact_id_text
            ):
                raise ValueError("claim_root_independent_manifest_view_mismatch")
            if manifest.media_type != "application/json":
                raise _ClaimRootSelectedPacketViewNotEstablished(
                    "claim_root_selected_packet_view_not_established"
                )
            selected_packet_view_ids.add(artifact_id_text)

        if remaining or self._scoped_packet_manifests(manifest_root) != scoped:
            raise ValueError("claim_root_independent_scope_not_established")
        for artifact_id in selected_packet_view_ids:
            if artifact_id not in default_packet_ids:
                raise _ClaimRootSelectedPacketViewNotEstablished(
                    "claim_root_selected_packet_view_not_established"
                )
        return tuple(
            sorted(
                rows,
                key=lambda row: (
                    ""
                    if row.decision_packet_ref is None
                    else str(row.decision_packet_ref.artifact_id),
                    str(row.ledger_artifact_ref.artifact_id),
                ),
            )
        )


@dataclass(frozen=True, slots=True)
class RepositoryClaimLedgerRootInventory:
    """Reconcile the owner packet snapshot against an independent store walk."""

    store: ArtifactStore
    decision_packets: DecisionPacketRootRepository
    independent_walk: ArtifactStoreClaimRootWalk
    issuance_evidence: ClaimLedgerIssuanceEvidenceIndex = field(
        default_factory=NoClaimLedgerIssuanceEvidenceIndex
    )
    inventory_scratch_directory: Path | None = None
    inventory_scratch_max_bytes: int | None = None
    inventory_resource_profile: InventoryResourceProfile | None = None

    def _basis_matches_censused_packet(
        self,
        *,
        basis_ref: ArtifactRef,
        censused_ref: ArtifactRef | None,
    ) -> bool:
        """Find a retained root through the default census without widening its reads."""

        if basis_ref == censused_ref:
            return True
        if (
            censused_ref is None
            or censused_ref.manifest_profile_sha256 is not None
            or basis_ref.manifest_profile_sha256 is None
            or basis_ref.artifact_id != censused_ref.artifact_id
            or basis_ref.kind != censused_ref.kind
            or basis_ref.media_type != censused_ref.media_type
        ):
            return False
        return (
            artifacts.legacy_default_artifact_id(self.store, basis_ref) == censused_ref.artifact_id
        )

    def _assessment_for(self, row: DecisionPacketRootRow) -> ClaimLedgerRootAssessment:
        evidence_ref = self.issuance_evidence.resolve_for_ledger(
            ledger_artifact_ref=row.ledger_artifact_ref,
        )
        if isinstance(evidence_ref, ClaimLedgerHeadResolutionNonReceipt):
            return ClaimLedgerRootAssessment(
                decision_packet_ref=row.decision_packet_ref,
                ledger_artifact_ref=row.ledger_artifact_ref,
                ledger_raw_cas_hash=row.ledger_raw_cas_hash,
                root_identity=None,
                root_receipt_ref=None,
                root_receipt_content_hash=None,
                root_issuance_evidence_ref=None,
                owner_key=None,
                disposition="not_established",
                failure_code="claim_root_issuance_evidence_not_established",
            )

        match: (
            tuple[ArtifactRef, ClaimLedgerRootStatement, ClaimLedgerRootBasisStatement] | None
        ) = None
        match_count = 0
        profile = c4_profile("claim_ledger_root")

        def inspect_root(artifact_id: artifacts.ArtifactID) -> None:
            nonlocal match, match_count
            manifest = self.store.get_manifest(artifact_id)
            if manifest.kind != profile.kind or manifest.media_type != profile.media_type:
                return
            root_ref = ArtifactRef(
                artifact_id=artifact_id,
                kind=manifest.kind,
                media_type=manifest.media_type,
            )
            root = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_root",
                ref=root_ref,
                model=ClaimLedgerRootStatement,
            )
            if not isinstance(root, ClaimLedgerRootStatement):
                return
            basis = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_root_basis",
                ref=root.basis_ref,
                model=ClaimLedgerRootBasisStatement,
            )
            if (
                isinstance(basis, ClaimLedgerRootBasisStatement)
                and root.issuance_evidence_ref == evidence_ref
                and basis.initial_ledger_ref == row.ledger_artifact_ref
                and basis.initial_ledger_content_hash == row.ledger_raw_cas_hash
                and self._basis_matches_censused_packet(
                    basis_ref=basis.decision_packet_ref,
                    censused_ref=row.decision_packet_ref,
                )
                and root.root_identity == root.basis_content_hash
                and root.basis_content_hash == c4_semantic_digest("claim_ledger_root_basis", basis)
            ):
                match_count += 1
                if match is None:
                    match = (root_ref, root, basis)

        _consume_complete_claim_store_ids(
            self.store,
            inspect_root,
            scratch_directory=self.inventory_scratch_directory,
            scratch_max_bytes=self.inventory_scratch_max_bytes,
            resource_profile=self.inventory_resource_profile,
            scratch_slot_id=(
                "claim-root-assessment-"
                + hashlib.sha256(
                    (
                        str(row.ledger_artifact_ref.artifact_id) + str(evidence_ref.artifact_id)
                    ).encode()
                ).hexdigest()
            ),
            ordered=True,
        )
        if match_count != 1 or match is None:
            return ClaimLedgerRootAssessment(
                decision_packet_ref=row.decision_packet_ref,
                ledger_artifact_ref=row.ledger_artifact_ref,
                ledger_raw_cas_hash=row.ledger_raw_cas_hash,
                root_identity=None,
                root_receipt_ref=None,
                root_receipt_content_hash=None,
                root_issuance_evidence_ref=evidence_ref,
                owner_key=None,
                disposition="not_established",
                failure_code=(
                    "claim_root_issuance_evidence_ambiguous"
                    if match_count
                    else "claim_root_issuance_evidence_mismatch"
                ),
            )
        root_ref, root, basis = match
        return ClaimLedgerRootAssessment(
            decision_packet_ref=row.decision_packet_ref,
            ledger_artifact_ref=row.ledger_artifact_ref,
            ledger_raw_cas_hash=row.ledger_raw_cas_hash,
            root_identity=root.root_identity,
            root_receipt_ref=root_ref,
            root_receipt_content_hash=c4_semantic_digest("claim_ledger_root", root),
            root_issuance_evidence_ref=evidence_ref,
            owner_key=basis.owner_key,
            disposition="migration_required",
            failure_code="claim_root_migration_required",
        )

    def resolve_complete_roots(
        self,
        *,
        selected_packet_ref: ArtifactRef | None = None,
    ) -> tuple[ClaimLedgerRootDenominatorReceipt, ArtifactRef, Digest]:
        """Reconcile the complete paths while pinning the exact issuance target."""

        # Alternate providers retain their existing read port. Their verified
        # rows still need to match the other walk and the exact requested ref.
        decision_packets = self.decision_packets
        if (
            self.inventory_scratch_directory is not None
            or self.inventory_scratch_max_bytes is not None
            or self.inventory_resource_profile is not None
        ):
            if type(decision_packets) is not ArtifactStoreDecisionPacketRootRepository:
                raise ValueError("claim_inventory_scratch_policy_not_supported")
            decision_packets = replace(
                decision_packets,
                inventory_scratch_directory=self.inventory_scratch_directory,
                inventory_scratch_max_bytes=self.inventory_scratch_max_bytes,
                inventory_resource_profile=self.inventory_resource_profile,
            )
        snapshot = (
            decision_packets.resolve_owner_snapshot(selected_packet_ref=selected_packet_ref)
            if selected_packet_ref is not None
            and isinstance(decision_packets, ArtifactStoreDecisionPacketRootRepository)
            else decision_packets.resolve_owner_snapshot()
        )
        persisted_snapshot = _read_profiled_statement(
            store=self.store,
            record="decision_packet_root_snapshot",
            ref=snapshot.snapshot_ref,
            model=DecisionPacketRootSnapshotStatement,
        )
        if (
            not isinstance(persisted_snapshot, DecisionPacketRootSnapshotStatement)
            or persisted_snapshot != snapshot.statement
            or c4_semantic_digest(
                "decision_packet_root_snapshot",
                persisted_snapshot,
            )
            != snapshot.snapshot_content_hash
        ):
            raise _ClaimRootDenominatorMismatch("claim_root_owner_snapshot_content_mismatch")
        independent_walk = self.independent_walk
        independent_rows = (
            independent_walk.enumerate_independently(selected_packet_ref=selected_packet_ref)
            if selected_packet_ref is not None
            and isinstance(independent_walk, FilesystemArtifactStoreClaimRootWalk)
            else independent_walk.enumerate_independently()
        )
        owner_rows = persisted_snapshot.ordered_rows
        if owner_rows != independent_rows:
            raise _ClaimRootDenominatorMismatch("claim_root_denominator_mismatch")
        independent_raw = to_canonical_bytes(
            [row.model_dump(mode="json", exclude_none=False) for row in independent_rows],
            CHRONOLOGY_CANON_SPEC,
        )
        assessments = tuple(self._assessment_for(row) for row in owner_rows)
        draft: dict[str, object] = {
            "owner_snapshot_ref": snapshot.snapshot_ref.model_dump(mode="json"),
            "owner_snapshot_content_hash": snapshot.snapshot_content_hash,
            "independent_walk_content_hash": _raw_content_hash(independent_raw),
            "owner_snapshot_row_count": len(owner_rows),
            "independent_walk_row_count": len(independent_rows),
            "declared_root_count": len(assessments),
            "assessments": [row.model_dump(mode="json") for row in assessments],
            "denominator_hash": "sha256:" + "0" * 64,
            "predicate_class": "independently_reconciled",
        }
        draft["denominator_hash"] = c4_semantic_digest(
            "claim_ledger_root_denominator",
            draft,
        )
        receipt = ClaimLedgerRootDenominatorReceipt.model_validate(draft)
        ref, content_hash = _persist_profiled_statement(
            store=self.store,
            record="claim_ledger_root_denominator",
            value=receipt,
        )
        return receipt, ref, content_hash


@runtime_checkable
class ClaimLedgerOwnerPort(Protocol):
    """Only authority-bearing Claim persistence and export boundary."""

    def persist_candidate_ledger(
        self,
        *,
        ledger: ClaimLedger,
        inputs: tuple[artifacts.InputRef, ...] = (),
    ) -> ArtifactRef:
        """Persist candidate bytes without issuing a root or current head."""
        ...

    def project_candidate_ledger(
        self,
        *,
        ledger: ClaimLedger,
    ) -> ClaimLedgerCandidateProjection:
        """Project candidate bytes without asserting currentness."""
        ...

    def prepare_initial_ledger(
        self,
        *,
        base_claims_ref: ArtifactRef,
        source_artifact_refs: tuple[ArtifactRef, ...],
    ) -> PreparedClaimLedgerInitialization | ClaimLedgerIssuanceNonReceipt:
        """Prepare an unadvertised initial ledger under an admitted policy."""
        ...

    def finalize_initial_root(
        self,
        *,
        preparation_ref: ArtifactRef,
        decision_packet_ref: ArtifactRef,
    ) -> ClaimLedgerHeadAdvanceReceipt | ClaimLedgerIssuanceNonReceipt:
        """Issue and register generation zero only after the packet is durable."""
        ...

    def resolve_current(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
    ) -> PersistedClaimLedgerHead | ClaimLedgerHeadResolutionNonReceipt:
        """Resolve one current root-verified head."""
        ...

    def resolve_current_for_packet(
        self,
        *,
        decision_packet_ref: ArtifactRef,
    ) -> PacketBoundClaimLedgerSnapshot | ClaimLedgerHeadResolutionNonReceipt:
        """Resolve complete retained source and PUBLIC eligibility for one packet."""
        ...

    def verify_historical_packet_snapshot(
        self,
        *,
        snapshot: PacketBoundClaimLedgerSnapshot,
        selected_public_claim_ids: tuple[str, ...] | None = None,
    ) -> AppendOnlyClaimLedger | ClaimLedgerHeadResolutionNonReceipt:
        """Verify immutable source and intrinsic PUBLIC eligibility of the selected claims."""
        ...

    def advance_verified_batch(
        self,
        *,
        verified_batch: _VerifiedCompletedEpochValidityBatch,
        decision_packet_ref: ArtifactRef,
    ) -> ClaimLifecycleBridgeAuthorityResult:
        """Apply one independently resolved completed Decision Validity batch."""
        ...

    def produce_owner_event_candidate(
        self,
        *,
        monitor_event_ref: ArtifactRef,
        predecessor_claim_id: str,
        successor_claim_ref: ArtifactRef,
        effective_at: datetime,
    ) -> ArtifactRef | ClaimLedgerHeadResolutionNonReceipt:
        """Produce an unsigned supersession candidate against the current owner head."""
        ...

    def append_verified_owner_event(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        owner_event_ref: ArtifactRef,
    ) -> ClaimLedgerHeadAdvanceReceipt:
        """Append one independently verified owner event."""
        ...

    def export_current(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        audience: ClaimExportAudience,
    ) -> ClaimLedgerExport | ClaimLedgerHeadResolutionNonReceipt:
        """Export only a root-verified current head."""
        ...

    def apply_current_export[Result](
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        audience: ClaimExportAudience,
        expected_packet_ref: ArtifactRef | None = None,
        apply: Callable[[PersistedClaimLedgerHead, ClaimLedgerExport], Result],
    ) -> Result | ClaimLedgerHeadResolutionNonReceipt:
        """Apply one consumer effect while the exact owner projection is held."""
        ...

    async def apply_current_export_async[Result](
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        audience: ClaimExportAudience,
        expected_packet_ref: ArtifactRef | None = None,
        timeout_seconds: float,
        apply: Callable[
            [PersistedClaimLedgerHead, ClaimLedgerExport, ClaimDeliveryLease], Awaitable[Result]
        ],
    ) -> Result | ClaimLedgerHeadResolutionNonReceipt:
        """Await one bounded delivery while the exact owner projection is held."""
        ...

    def migrate_legacy_roots(
        self,
    ) -> tuple[ClaimLedgerHeadAdvanceReceipt | ClaimLedgerHeadResolutionNonReceipt, ...]:
        """Reconcile every legacy ledger from the complete owner inventory."""
        ...


class CurrentDecisionPacketHeadReader(Protocol):
    """Resolve whether one exact decision-packet view is the current lineage head."""

    def is_current_selected_packet(self, packet_ref: ArtifactRef) -> bool:
        """Return whether the profiled packet is the registered scoped current head."""
        ...


class ClaimObjectionOwnerPort(Protocol):
    """Optional claim-objection capability without expanding the runtime owner contract."""

    def produce_claim_objection_candidate(
        self,
        *,
        review_packet_ref: ArtifactRef,
        review_decision_ref: ArtifactRef,
        target_claim_id: str,
    ) -> ArtifactRef | ClaimLedgerHeadResolutionNonReceipt:
        """Persist a claim-scoped candidate from one exact signed review decision."""
        ...

    def append_verified_claim_objection(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        owner_event_ref: ArtifactRef,
    ) -> ClaimLedgerHeadAdvanceReceipt:
        """Append a separately appointed objection as review-required for one claim."""
        ...


@dataclass(frozen=True, slots=True)
class ClaimLedgerExportService:
    """Narrow export intake: callers provide only an owner key and audience."""

    claim_owner: ClaimLedgerOwnerPort

    def export(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        audience: ClaimExportAudience,
    ) -> ClaimLedgerExport | ClaimLedgerHeadResolutionNonReceipt:
        """Resolve and format the owner's verified current head."""

        from polisyos.scientist.evidence.claims.export import ClaimLedgerExport

        result = self.claim_owner.export_current(owner_key=owner_key, audience=audience)
        if isinstance(result, ClaimLedgerExport):
            try:
                validated = ClaimLedgerExport.model_validate(result.model_dump(mode="python"))
                if validated.audience != audience:
                    raise ValueError("claim_export_audience_mismatch")
            except (TypeError, ValueError):
                return ClaimLedgerHeadResolutionNonReceipt(
                    status="rejected",
                    code="claim_head_content_mismatch",
                )
            return validated
        return result


def _recompute_claim_batch_mapping(
    *,
    store: ArtifactStore,
    batch_ref: ArtifactRef,
    batch_content_hash: Digest,
    packet_ref: ArtifactRef,
    query_context_ref: Digest,
    ledger_ref: ArtifactRef,
) -> tuple[ClaimDependencyDenominatorReceipt, ArtifactRef, Digest] | None:
    """Rebuild one complete mapping from stored batch and current ledger bytes."""
    try:
        raw = _read_exact_artifact(
            store=store,
            ref=batch_ref,
            expected_kind="scientist.decision_validity_epoch_batch_receipt",
            expected_media_type="application/json",
        )
        if _raw_content_hash(raw) != batch_content_hash:
            return None
        receipt = core_contracts.EpochValidityBatchReceipt.model_validate(from_canonical_bytes(raw))
        packet_id = str(packet_ref.artifact_id)
        keys = tuple(
            dict.fromkeys(
                target.dependency_key
                for target in receipt.targets
                if target.packet_ref == packet_id
            )
        )
        if (
            not keys
            or packet_id not in receipt.affected_packet_refs
            or receipt.requested_query_context_ref != query_context_ref
        ):
            return None
        result = ClaimDependencyDenominatorResolver(
            store=store,
            registry_path=_default_dependency_registry_path(),
            expected_registry_content_hash=_DEFAULT_DEPENDENCY_REGISTRY_CONTENT_HASH,
        ).resolve(
            ledger_artifact_ref=ledger_ref,
            batch_dependency_denominator_ref=receipt.dependency_denominator_ref,
            requested_dependency_keys=keys,
        )
        return result if isinstance(result, tuple) else None
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None


def _independently_reconcile_bridge_mapping(
    *, store: ArtifactStore, bridge: ClaimLifecycleBridgeResultStatement
) -> bool:
    """Rebuild a settled batch's mapping before releasing an older freeze."""

    result = _recompute_claim_batch_mapping(
        store=store,
        batch_ref=bridge.batch_receipt_ref,
        batch_content_hash=bridge.batch_receipt_content_hash,
        packet_ref=bridge.decision_packet_ref,
        query_context_ref=bridge.requested_query_context_ref,
        ledger_ref=bridge.prior_ledger_ref,
    )
    if result is None:
        return False
    denominator, ref, content_hash = result
    return (
        ref == bridge.dependency_denominator_ref
        and content_hash == bridge.dependency_denominator_content_hash
        and denominator.ledger_raw_cas_hash == bridge.prior_ledger_content_hash
        and denominator.ordered_affected_claim_ids == bridge.ordered_affected_claim_ids
        and not denominator.unresolved_requested_dependency_keys()
    )


def _pending_mapping_matches_current_head(
    *, store: ArtifactStore, pending: ClaimBridgePendingStatement, current: PersistedClaimLedgerHead
) -> bool:
    """Verify the complete dependency map against the head it would restrict."""

    if pending.mapping_status != "resolved" or pending.expected_head_ref != current.head_ref:
        return False
    result = _recompute_claim_batch_mapping(
        store=store,
        batch_ref=pending.batch_receipt_ref,
        batch_content_hash=pending.batch_receipt_content_hash,
        packet_ref=pending.decision_packet_ref,
        query_context_ref=pending.requested_query_context_ref,
        ledger_ref=current.statement.ledger_artifact_ref,
    )
    if result is None:
        return False
    denominator, ref, content_hash = result
    return (
        ref == pending.target_mapping_ref
        and content_hash == pending.target_mapping_content_hash
        and denominator.ledger_raw_cas_hash == current.statement.ledger_raw_cas_hash
        and denominator.ordered_affected_claim_ids == pending.ordered_affected_claim_ids
        and not denominator.unresolved_requested_dependency_keys()
    )


def _iter_complete_claim_store_ids(
    store: ArtifactStore,
    *,
    scratch_directory: Path | None = None,
    scratch_max_bytes: int | None = None,
    resource_profile: InventoryResourceProfile | None = None,
    ordered: bool = False,
) -> Iterator[artifacts.ArtifactID]:
    """Preserve full inventory verification while bounding the stock CAS scan."""

    if type(store) is FileSystemCAS and _has_stock_verified_inventory_cursor(store):
        yield from FileSystemCAS._iter_verified_artifact_ids(
            store,
            scratch_directory=scratch_directory,
            scratch_max_bytes=scratch_max_bytes,
            resource_profile=resource_profile,
        )
    else:
        # Custom backends and overridden inventory implementations retain
        # their own complete-inventory contracts and failure semantics.
        if scratch_directory is not None or scratch_max_bytes is not None or resource_profile:
            raise ValueError("claim_inventory_scratch_policy_not_supported")
        artifact_ids = store.iter_artifact_ids()
        yield from sorted(artifact_ids, key=str) if ordered else artifact_ids


@dataclass(frozen=True, slots=True)
class _GuardedClaimInventoryScanRequest:
    """Typed instructions for one provisional Claim inventory consumer."""

    scratch_directory: Path | None
    scratch_max_bytes: int | None
    scratch_slot_id: str
    max_manifest_bytes: int | None
    resource_profile: InventoryResourceProfile | None
    stop_probe: Callable[[], None] | None
    consume_artifact_id: Callable[[artifacts.ArtifactID], None]


GuardedClaimInventoryScanRequest = _GuardedClaimInventoryScanRequest


def _consume_complete_claim_store_ids(
    store: ArtifactStore,
    consume_artifact_id: Callable[[artifacts.ArtifactID], None],
    *,
    scratch_directory: Path | None,
    scratch_max_bytes: int | None,
    resource_profile: InventoryResourceProfile | None,
    scratch_slot_id: str,
    max_manifest_bytes: int | None = None,
    stop_probe: Callable[[], None] | None = None,
    ordered: bool = False,
) -> int:
    """Consume a complete stock or custom inventory before returning its count."""

    if type(store) is FileSystemCAS and _has_stock_verified_inventory_cursor(store):
        cursor = FileSystemCAS._iter_verified_artifact_ids(
            store,
            stop_probe=stop_probe,
            scratch_directory=scratch_directory,
            scratch_max_bytes=scratch_max_bytes,
            scratch_slot_id=scratch_slot_id,
            max_manifest_bytes=max_manifest_bytes,
            resource_profile=resource_profile,
        )
        count = 0
        for artifact_id in cursor:
            consume_artifact_id(artifact_id)
            count += 1
        return count

    guarded_port = artifacts._registered_runtime_cas_port_for(store)
    if guarded_port is not None:
        request = _GuardedClaimInventoryScanRequest(
            scratch_directory=scratch_directory,
            scratch_max_bytes=scratch_max_bytes,
            scratch_slot_id=scratch_slot_id,
            max_manifest_bytes=max_manifest_bytes,
            resource_profile=resource_profile,
            stop_probe=stop_probe,
            consume_artifact_id=consume_artifact_id,
        )
        return guarded_port.consume_verified_inventory_cursor(request)

    # Custom backends retain their complete-inventory contract and semantics.
    if scratch_directory is not None or scratch_max_bytes is not None or resource_profile:
        raise ValueError("claim_inventory_scratch_policy_not_supported")
    artifact_ids = store.iter_artifact_ids()
    if ordered:
        artifact_ids = sorted(artifact_ids, key=str)
    count = 0
    for artifact_id in artifact_ids:
        consume_artifact_id(artifact_id)
        count += 1
    return count


@dataclass(frozen=True, slots=True)
class ClaimPendingCheckpointPolicy:
    """Owner-selected storage and interval for restartable pending scans."""

    directory: Path
    max_bytes: int
    minimum_free_bytes: int
    checkpoint_interval: int


def _resolve_claim_pending_projection(
    *,
    store: ArtifactStore,
    current: PersistedClaimLedgerHead,
    observed_batches: EpochValidityOwnerSnapshot | None,
    scratch_directory: Path | None = None,
    scratch_max_bytes: int | None = None,
    resource_profile: InventoryResourceProfile | None = None,
    checkpoint_policy: ClaimPendingCheckpointPolicy | None = None,
) -> ClaimBridgePendingProjection:
    """Reconcile pending receipts against the exact verified current head."""

    from polisyos.scientist.evidence.claims.owner_events import OWNER_EVENT_BRIDGE_KIND

    root = _read_profiled_statement(
        store=store,
        record="claim_ledger_root",
        ref=current.statement.root_receipt_ref,
        model=ClaimLedgerRootStatement,
    )
    if not isinstance(root, ClaimLedgerRootStatement):
        raise ValueError("claim_pending_root_type_mismatch")
    basis = _read_profiled_statement(
        store=store,
        record="claim_ledger_root_basis",
        ref=root.basis_ref,
        model=ClaimLedgerRootBasisStatement,
    )
    if not isinstance(basis, ClaimLedgerRootBasisStatement):
        raise ValueError("claim_pending_basis_type_mismatch")
    current_packet_ref = basis.decision_packet_ref
    current_packet_id = str(current_packet_ref.artifact_id)
    resolved_pending_ids: set[str] = set()
    resolved_batches: dict[
        tuple[str, str, str, str], tuple[ClaimLifecycleBridgeResultStatement, int]
    ] = {}
    materialized_batch_packets: set[tuple[str, str]] = set()
    # The independently verified head has exactly one ordered bridge per
    # generation, so this index is the generation on which a bridge operated.
    if len(current.statement.bridge_result_refs) != current.statement.generation:
        raise ValueError("claim_pending_generation_bridge_count_mismatch")
    for prior_generation, bridge_ref in enumerate(current.statement.bridge_result_refs):
        if bridge_ref.kind == OWNER_EVENT_BRIDGE_KIND:
            # The owner's complete head verifier has already replayed this profile.
            continue
        bridge = _read_profiled_statement(
            store=store,
            record="claim_bridge_result",
            ref=bridge_ref,
            model=ClaimLifecycleBridgeResultStatement,
        )
        if not isinstance(bridge, ClaimLifecycleBridgeResultStatement):
            raise ValueError("claim_bridge_result_type_mismatch")
        if (
            bridge.decision_packet_ref != current_packet_ref
            or bridge.decision_packet_content_hash != basis.decision_packet_content_hash
        ):
            raise ValueError("claim_bridge_result_packet_mismatch")
        resolved_pending_ids.add(str(bridge.pending_ref.artifact_id))
        resolved_batches[
            (
                str(bridge.batch_receipt_ref.artifact_id),
                current_packet_id,
                bridge.batch_receipt_content_hash,
                bridge.requested_query_context_ref,
            )
        ] = (bridge, prior_generation)
        materialized_batch_packets.add(
            (
                str(bridge.batch_receipt_ref.artifact_id),
                current_packet_id,
            )
        )

    eligible_expected_heads: dict[str, int] = {
        str(current.head_ref.artifact_id): current.statement.generation
    }
    cursor = current
    while cursor.statement.predecessor_head_ref is not None:
        predecessor_ref = cursor.statement.predecessor_head_ref
        predecessor_statement = _read_profiled_statement(
            store=store,
            record="claim_ledger_head",
            ref=predecessor_ref,
            model=ClaimLedgerHeadStatement,
        )
        if not isinstance(predecessor_statement, ClaimLedgerHeadStatement):
            raise ValueError("claim_pending_predecessor_type_mismatch")
        if (
            predecessor_statement.owner_key != current.statement.owner_key
            or predecessor_statement.root_identity != current.statement.root_identity
            or predecessor_statement.generation + 1 != cursor.statement.generation
        ):
            raise ValueError("claim_pending_predecessor_chain_mismatch")
        eligible_expected_heads[str(predecessor_ref.artifact_id)] = predecessor_statement.generation
        cursor = PersistedClaimLedgerHead(
            head_ref=predecessor_ref,
            head_content_hash=c4_semantic_digest(
                "claim_ledger_head",
                predecessor_statement,
            ),
            statement=predecessor_statement,
        )

    pending_profile = c4_profile("claim_bridge_pending")
    active: list[PersistedClaimBridgePending] = []

    def evaluate_manifest(artifact_id: artifacts.ArtifactID, manifest: Any) -> bytes | None:
        if (
            manifest.kind != pending_profile.kind
            or manifest.media_type != pending_profile.media_type
            or str(artifact_id) in resolved_pending_ids
        ):
            return None
        pending_ref = ArtifactRef(
            artifact_id=artifact_id,
            kind=manifest.kind,
            media_type=manifest.media_type,
        )
        statement = _read_profiled_statement(
            store=store,
            record="claim_bridge_pending",
            ref=pending_ref,
            model=ClaimBridgePendingStatement,
        )
        if not (
            isinstance(statement, ClaimBridgePendingStatement)
            and statement.decision_packet_ref == current_packet_ref
            and statement.decision_packet_content_hash == basis.decision_packet_content_hash
            and statement.expected_head_ref is not None
            and str(statement.expected_head_ref.artifact_id) in eligible_expected_heads
        ):
            return None
        return c4_canonical_bytes("claim_bridge_pending", statement)

    def evaluate_pending(artifact_id: artifacts.ArtifactID, kind: str) -> bytes | None:
        if kind != pending_profile.kind or str(artifact_id) in resolved_pending_ids:
            return None
        return evaluate_manifest(artifact_id, store.get_manifest(artifact_id))

    def accept_pending(artifact_id: artifacts.ArtifactID, payload: bytes) -> None:
        statement = ClaimBridgePendingStatement.model_validate(from_canonical_bytes(payload))
        pending_ref = ArtifactRef(
            artifact_id=artifact_id,
            kind=pending_profile.kind,
            media_type=pending_profile.media_type,
        )
        materialized_batch_packets.add(
            (
                str(statement.batch_receipt_ref.artifact_id),
                current_packet_id,
            )
        )
        active.append(
            PersistedClaimBridgePending(
                pending_ref=pending_ref,
                pending_content_hash=c4_semantic_digest("claim_bridge_pending", statement),
                statement=statement,
            )
        )

    if checkpoint_policy is None:
        # Exhaust the complete verified inventory before using this projection.
        def accept_inventory_member(artifact_id: artifacts.ArtifactID) -> None:
            payload = evaluate_manifest(artifact_id, store.get_manifest(artifact_id))
            if payload is not None:
                accept_pending(artifact_id, payload)

        _consume_complete_claim_store_ids(
            store,
            accept_inventory_member,
            scratch_directory=scratch_directory,
            scratch_max_bytes=scratch_max_bytes,
            resource_profile=resource_profile,
            scratch_slot_id=(
                "claim-pending-"
                + hashlib.sha256(current.statement.owner_key.model_dump_json().encode()).hexdigest()
            ),
        )
    else:
        if type(store) is not FileSystemCAS or not _has_stock_verified_inventory_cursor(store):
            raise ValueError("claim_pending_checkpoint_backend_not_supported")
        if (
            resource_profile is not None
            and checkpoint_policy.minimum_free_bytes < resource_profile.minimum_free_bytes
        ):
            raise ValueError("claim_pending_checkpoint_reserve_below_inventory_profile")
        from polisyos.scientist.evidence.claims._pending_checkpoint_scan import (
            scan_claim_pending_with_checkpoint,
        )

        slot = (
            "claim-"
            + hashlib.sha256(current.statement.owner_key.model_dump_json().encode()).hexdigest()
        )
        epoch_digest = hashlib.sha256()
        if observed_batches is not None:
            for row in observed_batches.completed:
                epoch_digest.update(row.batch_receipt_ref.model_dump_json().encode())
                epoch_digest.update(row.batch_receipt_content_hash.encode())
                epoch_digest.update(b"\n")
            for row in observed_batches.pending:
                epoch_digest.update(row.model_dump_json().encode())
                epoch_digest.update(b"\n")
        checkpoint_context = to_canonical_bytes(
            {
                "schema_version": "polisyos.claim-pending.checkpoint-context.v1",
                "owner_key": current.statement.owner_key.model_dump(mode="json"),
                "head_ref": current.head_ref.model_dump(mode="json"),
                "head_content_hash": current.head_content_hash,
                "packet_ref": current_packet_ref.model_dump(mode="json"),
                "registry_hash": _DEFAULT_DEPENDENCY_REGISTRY_CONTENT_HASH,
                "epoch_denominator_established": observed_batches is not None,
                "epoch_snapshot_sha256": epoch_digest.hexdigest(),
            }
        )
        scan_claim_pending_with_checkpoint(
            store=store,
            checkpoint_directory=checkpoint_policy.directory,
            checkpoint_slot=slot,
            checkpoint_max_bytes=checkpoint_policy.max_bytes,
            disk_reserve_bytes=checkpoint_policy.minimum_free_bytes,
            checkpoint_every=checkpoint_policy.checkpoint_interval,
            context=checkpoint_context,
            scratch_directory=scratch_directory,
            scratch_max_bytes=scratch_max_bytes,
            resource_profile=resource_profile,
            evaluate=evaluate_pending,
            accept=accept_pending,
        )

    # Finish consuming the complete inventory before rebuilding mappings.
    # Rebuilding can persist derived records and must not alter the snapshot
    # while an inventory cursor is still observing it.
    unsettled: list[PersistedClaimBridgePending] = []
    reconciled_batches: dict[tuple[str, str, str, str], bool] = {}
    for row in active:
        statement = row.statement
        batch_key = (
            str(statement.batch_receipt_ref.artifact_id),
            current_packet_id,
            statement.batch_receipt_content_hash,
            statement.requested_query_context_ref,
        )
        prior_result = resolved_batches.get(batch_key)
        if statement.expected_head_ref is None:
            raise ValueError("claim_pending_expected_head_missing")
        expected_generation = eligible_expected_heads[str(statement.expected_head_ref.artifact_id)]
        if prior_result is not None and expected_generation <= prior_result[1]:
            bridge, _ = prior_result
            if batch_key not in reconciled_batches:
                reconciled_batches[batch_key] = _independently_reconcile_bridge_mapping(
                    store=store, bridge=bridge
                )
            if reconciled_batches[batch_key]:
                # Only a newly reconstructed mapping for the applied generation
                # can settle retries frozen against older generations.
                continue
        unsettled.append(row)
    active = unsettled
    active.sort(key=lambda row: str(row.pending_ref.artifact_id))
    unmaterialized: tuple[ArtifactRef, ...] = ()
    epoch_pending_ids: tuple[str, ...] = ()
    denominator_established = observed_batches is not None
    if observed_batches is not None:
        epoch_pending_ids = tuple(
            sorted(
                batch.batch_id
                for batch in observed_batches.pending
                if any(target.packet_ref == current_packet_id for target in batch.targets)
            )
        )
        unmaterialized = tuple(
            sorted(
                (
                    row.batch_receipt_ref
                    for row in observed_batches.completed
                    if current_packet_id in row.receipt.affected_packet_refs
                    and (
                        str(row.batch_receipt_ref.artifact_id),
                        current_packet_id,
                    )
                    not in materialized_batch_packets
                ),
                key=lambda ref: str(ref.artifact_id),
            )
        )
    affected = tuple(
        sorted(
            {claim_id for row in active for claim_id in row.statement.ordered_affected_claim_ids}
        )
    )
    return ClaimBridgePendingProjection(
        active_pendings=tuple(active),
        unmaterialized_batch_receipt_refs=unmaterialized,
        epoch_pending_batch_ids=epoch_pending_ids,
        ordered_affected_claim_ids=affected,
        unresolved_mapping=(
            not denominator_established
            or bool(unmaterialized)
            or bool(epoch_pending_ids)
            or any(row.statement.mapping_status == "unresolved" for row in active)
            or any(row.statement.expected_head_ref != current.head_ref for row in active)
            or any(
                not _pending_mapping_matches_current_head(
                    store=store, pending=row.statement, current=current
                )
                for row in active
                if row.statement.mapping_status == "resolved"
            )
        ),
        completed_batch_denominator_established=denominator_established,
    )


def _snapshot_completed_epoch_batches(
    owner: EpochValidityCompletedBatchEvidenceDenominator | None,
    *,
    store: ArtifactStore,
) -> EpochValidityOwnerSnapshot | None:
    """Capture a producer-owned snapshot without waiting under a Claim lock.

    This profile admits only the canonical validity owner on the same store.
    Other backends need an independently verified equivalent before use.
    """

    if owner is None:
        return None
    from polisyos.scientist.validation import DecisionValidityService

    if type(owner) is not DecisionValidityService or owner.store is not store:
        raise _ClaimEpochSnapshotUnavailable("claim_epoch_snapshot_unavailable")
    try:
        with DecisionValidityService.hold_completed_epoch_snapshot(owner) as held:
            return held
    except BlockingIOError as error:
        raise _ClaimEpochSnapshotUnavailable("claim_epoch_snapshot_unavailable") from error


@contextmanager
def _hold_reconciled_epoch_snapshot(
    *,
    owner: EpochValidityCompletedBatchEvidenceDenominator | None,
    observed: EpochValidityOwnerSnapshot | None,
    store: ArtifactStore,
) -> Iterator[None]:
    """Pin and recheck the producer's denominator through one visible result."""

    if owner is None or observed is None:
        # The pending projection already declares the denominator unknown.
        yield
        return
    from polisyos.scientist.validation import DecisionValidityService

    if type(owner) is not DecisionValidityService or owner.store is not store:
        raise _ClaimEpochSnapshotUnavailable("claim_epoch_snapshot_unavailable")
    try:
        with DecisionValidityService.hold_completed_epoch_snapshot(owner) as held:
            if held != observed:
                raise _ClaimEpochSnapshotUnavailable("claim_epoch_snapshot_unavailable")
            yield
    except BlockingIOError as error:
        # A nonblocking attempt preserves lock order: an epoch writer may be
        # waiting for the Claim lock already held by this reader.
        raise _ClaimEpochSnapshotUnavailable("claim_epoch_snapshot_unavailable") from error


@dataclass(frozen=True, slots=True)
class UnappointedClaimLedgerOwner:
    """Production default when no institutional Claim root authority exists."""

    store: ArtifactStore

    def persist_candidate_ledger(
        self,
        *,
        ledger: ClaimLedger,
        inputs: tuple[artifacts.InputRef, ...] = (),
    ) -> ArtifactRef:
        """Persist candidate bytes while leaving currentness unestablished."""

        from polisyos.scientist.evidence.claims.ledger import _persist_claim_ledger

        return _persist_claim_ledger(
            self.store,
            ledger,
            inputs=list(inputs) if inputs else None,
            return_selected_profile=True,
        )

    def project_candidate_ledger(
        self,
        *,
        ledger: ClaimLedger,
    ) -> ClaimLedgerCandidateProjection:
        """Project candidate data while retaining absent authority."""

        from polisyos.scientist.evidence.claims.export import (
            _blocked_claim_summary,
            _claim_ledger_summary,
        )

        return ClaimLedgerCandidateProjection(
            ledger_summary=_claim_ledger_summary(ledger),
            blocked_summary=_blocked_claim_summary(ledger),
        )

    def prepare_initial_ledger(
        self,
        *,
        base_claims_ref: ArtifactRef,
        source_artifact_refs: tuple[ArtifactRef, ...],
    ) -> ClaimLedgerIssuanceNonReceipt:
        del base_claims_ref, source_artifact_refs
        return ClaimLedgerIssuanceNonReceipt(
            status="not_established",
            code="claim_root_issuance_not_established",
        )

    def finalize_initial_root(
        self,
        *,
        preparation_ref: ArtifactRef,
        decision_packet_ref: ArtifactRef,
    ) -> ClaimLedgerIssuanceNonReceipt:
        del preparation_ref, decision_packet_ref
        return ClaimLedgerIssuanceNonReceipt(
            status="not_established",
            code="claim_root_issuance_not_established",
        )

    def resolve_current(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
    ) -> ClaimLedgerHeadResolutionNonReceipt:
        del owner_key
        return ClaimLedgerHeadResolutionNonReceipt(
            status="not_established",
            code="claim_head_absent",
        )

    def resolve_current_for_packet(
        self,
        *,
        decision_packet_ref: ArtifactRef,
    ) -> ClaimLedgerHeadResolutionNonReceipt:
        """Refuse packet-bound currentness without an appointed Claim owner."""
        del decision_packet_ref
        return ClaimLedgerHeadResolutionNonReceipt(
            status="not_established",
            code="claim_head_absent",
        )

    def verify_historical_packet_snapshot(
        self,
        *,
        snapshot: PacketBoundClaimLedgerSnapshot,
        selected_public_claim_ids: tuple[str, ...] | None = None,
    ) -> ClaimLedgerHeadResolutionNonReceipt:
        """Refuse historical Claim authority without an appointed source verifier."""
        del snapshot, selected_public_claim_ids
        return ClaimLedgerHeadResolutionNonReceipt(
            status="not_established",
            code="claim_head_issuance_unverified",
        )

    def advance_verified_batch(
        self,
        *,
        verified_batch: _VerifiedCompletedEpochValidityBatch,
        decision_packet_ref: ArtifactRef,
    ) -> ClaimLifecycleBridgeNonReceipt:
        try:
            packet_row = _resolve_decision_packet_claim_ledger(
                store=self.store,
                packet_ref=decision_packet_ref,
            )
            denominator = verified_batch.dependency_denominator
            affected_claim_ids = (
                denominator.ordered_affected_claim_ids
                if verified_batch.mapping_status == "resolved" and denominator is not None
                else ()
            )
            pending = _persist_claim_bridge_pending(
                store=self.store,
                statement=ClaimBridgePendingStatement(
                    batch_receipt_ref=verified_batch.evidence.batch_receipt_ref,
                    batch_receipt_content_hash=(verified_batch.evidence.batch_receipt_content_hash),
                    decision_packet_ref=decision_packet_ref,
                    decision_packet_content_hash=packet_row.decision_packet_content_hash,
                    requested_query_context_ref=(
                        verified_batch.evidence.receipt.requested_query_context_ref
                    ),
                    target_mapping_ref=verified_batch.target_mapping_ref,
                    target_mapping_content_hash=(verified_batch.target_mapping_content_hash),
                    ordered_affected_claim_ids=affected_claim_ids,
                    expected_head_ref=None,
                    mapping_status=verified_batch.mapping_status,
                    limitation_code=(
                        "claim_target_denominator_unresolved"
                        if verified_batch.mapping_status == "unresolved"
                        else None
                    ),
                ),
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLifecycleBridgeNonReceipt(
                code="claim_batch_evidence_rejected",
                decisive_evidence_refs=(verified_batch.evidence.batch_receipt_ref,),
            )
        return ClaimLifecycleBridgeNonReceipt(
            code=(
                "claim_target_denominator_unresolved"
                if verified_batch.mapping_status == "unresolved"
                else "claim_ledger_owner_not_established"
            ),
            pending=pending,
            decisive_evidence_refs=(
                verified_batch.evidence.batch_receipt_ref,
                decision_packet_ref,
                verified_batch.target_mapping_ref,
            ),
        )

    def produce_owner_event_candidate(
        self,
        *,
        monitor_event_ref: ArtifactRef,
        predecessor_claim_id: str,
        successor_claim_ref: ArtifactRef,
        effective_at: datetime,
    ) -> ClaimLedgerHeadResolutionNonReceipt:
        """Refuse to invent the owner/root required to bind a candidate."""

        del monitor_event_ref, predecessor_claim_id, successor_claim_ref, effective_at
        return ClaimLedgerHeadResolutionNonReceipt(
            status="not_established",
            code="claim_head_absent",
        )

    def append_verified_owner_event(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        owner_event_ref: ArtifactRef,
    ) -> ClaimLedgerHeadResolutionNonReceipt:
        del owner_key, owner_event_ref
        return ClaimLedgerHeadResolutionNonReceipt(
            status="not_established",
            code="claim_owner_event_authority_unappointed",
        )

    def produce_claim_objection_candidate(
        self,
        *,
        review_packet_ref: ArtifactRef,
        review_decision_ref: ArtifactRef,
        target_claim_id: str,
    ) -> ClaimLedgerHeadResolutionNonReceipt:
        """Keep objection candidate production unestablished without a current Claim head."""

        del review_packet_ref, review_decision_ref, target_claim_id
        return ClaimLedgerHeadResolutionNonReceipt(
            status="not_established",
            code="claim_head_absent",
        )

    def append_verified_claim_objection(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        owner_event_ref: ArtifactRef,
    ) -> ClaimLedgerHeadResolutionNonReceipt:
        """Keep objection admission unestablished in the unappointed production owner."""

        del owner_key, owner_event_ref
        return ClaimLedgerHeadResolutionNonReceipt(
            status="not_established",
            code="claim_objection_authority_unappointed",
        )

    def export_current(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        audience: ClaimExportAudience,
    ) -> ClaimLedgerHeadResolutionNonReceipt:
        del owner_key, audience
        return ClaimLedgerHeadResolutionNonReceipt(
            status="not_established",
            code="claim_head_absent",
        )

    def apply_current_export[Result](
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        audience: ClaimExportAudience,
        expected_packet_ref: ArtifactRef | None = None,
        apply: Callable[[PersistedClaimLedgerHead, ClaimLedgerExport], Result],
    ) -> ClaimLedgerHeadResolutionNonReceipt:
        """Refuse consumer effects while the Claim authority is unappointed."""
        del owner_key, audience, expected_packet_ref, apply
        return ClaimLedgerHeadResolutionNonReceipt(
            status="not_established", code="claim_head_absent"
        )

    async def apply_current_export_async[Result](
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        audience: ClaimExportAudience,
        expected_packet_ref: ArtifactRef | None = None,
        timeout_seconds: float,
        apply: Callable[
            [PersistedClaimLedgerHead, ClaimLedgerExport, ClaimDeliveryLease], Awaitable[Result]
        ],
    ) -> ClaimLedgerHeadResolutionNonReceipt:
        """Refuse async delivery without an appointed Claim authority."""
        del owner_key, audience, expected_packet_ref, timeout_seconds, apply
        return ClaimLedgerHeadResolutionNonReceipt(
            status="not_established", code="claim_head_absent"
        )

    def migrate_legacy_roots(
        self,
    ) -> tuple[ClaimLedgerHeadResolutionNonReceipt, ...]:
        return (
            ClaimLedgerHeadResolutionNonReceipt(
                status="not_established",
                code="claim_head_absent",
            ),
        )


@dataclass(frozen=True, slots=True)
class _RepositoryClaimLedgerOwner:
    """Real owner mechanism, constructible only with explicit authority dependencies."""

    store: ArtifactStore
    policy_resolver: ClaimLedgerInitializationPolicyResolver
    root_issuer: ClaimLedgerRootIssuer | None = None
    issuance_verifier: ClaimLedgerIssuanceVerifier | None = None
    head_index_root: Path | None = None
    decision_packets: DecisionPacketRootRepository | None = None
    independent_walk: ArtifactStoreClaimRootWalk | None = None
    completed_batches: EpochValidityCompletedBatchEvidenceDenominator | None = None
    issuance_evidence: ClaimLedgerIssuanceEvidenceIndex = field(
        default_factory=NoClaimLedgerIssuanceEvidenceIndex
    )
    owner_event_authority: ClaimSupersessionAuthority | None = None
    claim_objection_authority: ClaimObjectionAuthority | None = None
    decision_packet_currentness_reader: CurrentDecisionPacketHeadReader | None = None
    inventory_scratch_directory: Path | None = None
    inventory_scratch_max_bytes: int | None = None
    inventory_resource_profile: InventoryResourceProfile | None = None
    pending_checkpoint_policy: ClaimPendingCheckpointPolicy | None = None
    source_rights: SourceRightsJournal | None = None

    def _head_cas(self) -> _LockedClaimLedgerHeadCAS:
        """Build the sole pointer mutator with the owner's closure verifier."""

        assert_not_owner_delivery_reentry()
        if self.head_index_root is None:
            raise RuntimeError("claim_head_index_root_not_established")
        return _LockedClaimLedgerHeadCAS(
            store=self.store,
            root=self.head_index_root,
            closure_verifier=self._verify_closed_head,
        )

    def _verify_closed_head(
        self,
        head: PersistedClaimLedgerHead,
    ) -> ClaimLedgerHeadResolutionNonReceipt | None:
        """Verify the complete immutable-root and current-ledger closure."""

        if self.issuance_verifier is None:
            return ClaimLedgerHeadResolutionNonReceipt(
                status="not_established",
                code="claim_head_issuance_unverified",
            )
        try:
            root = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_root",
                ref=head.statement.root_receipt_ref,
                model=ClaimLedgerRootStatement,
            )
            if not isinstance(root, ClaimLedgerRootStatement):
                raise ValueError("claim_head_root_type_mismatch")
            basis = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_root_basis",
                ref=root.basis_ref,
                model=ClaimLedgerRootBasisStatement,
            )
            if not isinstance(basis, ClaimLedgerRootBasisStatement):
                raise ValueError("claim_head_basis_type_mismatch")
            preparation = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_preparation",
                ref=basis.preparation_ref,
                model=ClaimLedgerPreparationStatement,
            )
            denominator = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_root_denominator",
                ref=basis.denominator_receipt_ref,
                model=ClaimLedgerRootDenominatorReceipt,
            )
            if (
                not isinstance(preparation, ClaimLedgerPreparationStatement)
                or not isinstance(denominator, ClaimLedgerRootDenominatorReceipt)
                or head.statement.root_identity != root.root_identity
                or head.statement.root_receipt_content_hash
                != c4_semantic_digest("claim_ledger_root", root)
                or root.basis_content_hash != c4_semantic_digest("claim_ledger_root_basis", basis)
                or basis.owner_key != head.statement.owner_key
                or basis.preparation_content_hash
                != c4_semantic_digest("claim_ledger_preparation", preparation)
                or basis.denominator_receipt_content_hash
                != c4_semantic_digest("claim_ledger_root_denominator", denominator)
                or preparation.owner_key != head.statement.owner_key
                or preparation.initial_ledger_ref != basis.initial_ledger_ref
                or preparation.initial_ledger_content_hash != basis.initial_ledger_content_hash
            ):
                raise ValueError("claim_head_root_closure_mismatch")

            packet_raw = _read_exact_artifact(
                store=self.store,
                ref=basis.decision_packet_ref,
                expected_kind="scientist.decision_packet",
                expected_media_type="application/json",
            )
            packet_row = _packet_root_row(
                store=self.store,
                packet_ref=basis.decision_packet_ref,
            )
            if (
                packet_row is None
                or _raw_content_hash(packet_raw) != basis.decision_packet_content_hash
                or packet_row.ledger_artifact_ref != basis.initial_ledger_ref
                or packet_row.ledger_raw_cas_hash != basis.initial_ledger_content_hash
            ):
                raise ValueError("claim_head_packet_or_ledger_content_mismatch")

            from polisyos.scientist.evidence.claims.audit import (
                CLAIM_LEDGER_V2_KIND,
                CLAIM_LEDGER_V2_SCHEMA_NAME,
                CLAIM_LEDGER_V2_SCHEMA_VERSION,
                _load_append_only_claim_ledger,
            )

            current_ledger = _load_append_only_claim_ledger(
                self.store,
                head.statement.ledger_artifact_ref,
            )
            current_ledger_raw = _read_exact_artifact(
                store=self.store,
                ref=head.statement.ledger_artifact_ref,
                expected_kind=CLAIM_LEDGER_V2_KIND,
                expected_media_type="application/json",
                expected_schema=artifacts.SchemaInfo(
                    name=CLAIM_LEDGER_V2_SCHEMA_NAME,
                    version=CLAIM_LEDGER_V2_SCHEMA_VERSION,
                ),
            )
            if _raw_content_hash(current_ledger_raw) != head.statement.ledger_raw_cas_hash:
                raise ValueError("claim_head_ledger_content_mismatch")
            prior_ledger_ref = basis.initial_ledger_ref
            prior_ledger_hash = basis.initial_ledger_content_hash
            last_ledger = _load_append_only_claim_ledger(
                self.store,
                basis.initial_ledger_ref,
            )
            from polisyos.scientist.evidence.claims.owner_events import (
                CLAIM_OBJECTION_EVENT_KIND,
                OWNER_EVENT_BRIDGE_KIND,
                ClaimObjectionAuthority,
                ClaimSupersessionBridgeStatement,
                apply_claim_objection_owner_event,
                apply_claim_supersession_owner_event,
                resolve_claim_objection_owner_event,
                resolve_claim_supersession_owner_event,
            )

            applied_owner_events: set[str] = set()
            if head.statement.generation != len(head.statement.bridge_result_refs):
                raise ValueError("claim_head_generation_bridge_count_mismatch")
            for bridge_result_ref in head.statement.bridge_result_refs:
                if bridge_result_ref.kind == OWNER_EVENT_BRIDGE_KIND:
                    owner_bridge = _read_profiled_statement(
                        store=self.store,
                        record="claim_owner_event_bridge",
                        ref=bridge_result_ref,
                        model=ClaimSupersessionBridgeStatement,
                    )
                    if (
                        not isinstance(owner_bridge, ClaimSupersessionBridgeStatement)
                        or owner_bridge.appointment_content_hash
                        != str(owner_bridge.appointment_ref.artifact_id)
                        or str(owner_bridge.owner_event_ref.artifact_id) in applied_owner_events
                        or owner_bridge.owner_key != head.statement.owner_key
                        or owner_bridge.decision_packet_ref != basis.decision_packet_ref
                        or owner_bridge.prior_ledger_ref != prior_ledger_ref
                        or owner_bridge.prior_ledger_content_hash != prior_ledger_hash
                        or owner_bridge.owner_event_content_hash
                        != str(owner_bridge.owner_event_ref.artifact_id)
                    ):
                        raise ValueError("claim_head_owner_event_bridge_mismatch")
                    if owner_bridge.owner_event_ref.kind == CLAIM_OBJECTION_EVENT_KIND:
                        configured_authority = self.claim_objection_authority
                        if configured_authority is None:
                            raise ValueError("claim_head_objection_bridge_mismatch")
                        authority = ClaimObjectionAuthority(
                            appointment_ref=owner_bridge.appointment_ref,
                            appointment_verifier=configured_authority.appointment_verifier,
                            reviewer_verifier=configured_authority.reviewer_verifier,
                        )
                        owner_event = resolve_claim_objection_owner_event(
                            store=self.store,
                            owner_event_ref=owner_bridge.owner_event_ref,
                            authority=authority,
                            expected_owner_key=head.statement.owner_key,
                        )
                        if (
                            owner_event.prior_ledger_ref != prior_ledger_ref
                            or owner_event.prior_ledger_content_hash != prior_ledger_hash
                            or owner_event.decision_packet_ref != basis.decision_packet_ref
                        ):
                            raise ValueError("claim_head_objection_input_mismatch")
                        recomputed = apply_claim_objection_owner_event(
                            store=self.store,
                            ledger=last_ledger,
                            event=owner_event,
                            owner_event_ref=owner_bridge.owner_event_ref,
                        )
                    else:
                        authority = self.owner_event_authority
                        if (
                            authority is None
                            or owner_bridge.appointment_ref != authority.appointment_ref
                        ):
                            raise ValueError("claim_head_owner_event_bridge_mismatch")
                        owner_event = resolve_claim_supersession_owner_event(
                            store=self.store,
                            owner_event_ref=owner_bridge.owner_event_ref,
                            authority=authority,
                            expected_owner_key=head.statement.owner_key,
                        )
                        if (
                            owner_event.prior_ledger_ref != prior_ledger_ref
                            or owner_event.prior_ledger_content_hash != prior_ledger_hash
                            or owner_event.decision_packet_ref != basis.decision_packet_ref
                        ):
                            raise ValueError("claim_head_owner_event_input_mismatch")
                        recomputed = apply_claim_supersession_owner_event(
                            store=self.store,
                            ledger=last_ledger,
                            event=owner_event,
                            owner_event_ref=owner_bridge.owner_event_ref,
                        )
                    owner_next_raw = _read_exact_artifact(
                        store=self.store,
                        ref=owner_bridge.next_ledger_ref,
                        expected_kind=CLAIM_LEDGER_V2_KIND,
                        expected_media_type="application/json",
                        expected_schema=artifacts.SchemaInfo(
                            name=CLAIM_LEDGER_V2_SCHEMA_NAME,
                            version=CLAIM_LEDGER_V2_SCHEMA_VERSION,
                        ),
                    )
                    owner_next_ledger = _load_append_only_claim_ledger(
                        self.store,
                        owner_bridge.next_ledger_ref,
                    )
                    if (
                        _raw_content_hash(owner_next_raw) != owner_bridge.next_ledger_content_hash
                        or to_canonical_bytes(recomputed, canon.CanonSpec(forbid_floats=False))
                        != owner_next_raw
                    ):
                        raise ValueError("claim_head_owner_event_replay_mismatch")
                    applied_owner_events.add(str(owner_bridge.owner_event_ref.artifact_id))
                    prior_ledger_ref = owner_bridge.next_ledger_ref
                    prior_ledger_hash = owner_bridge.next_ledger_content_hash
                    last_ledger = owner_next_ledger
                    continue
                bridge_result = _read_profiled_statement(
                    store=self.store,
                    record="claim_bridge_result",
                    ref=bridge_result_ref,
                    model=ClaimLifecycleBridgeResultStatement,
                )
                if not isinstance(bridge_result, ClaimLifecycleBridgeResultStatement):
                    raise ValueError("claim_head_bridge_result_type_mismatch")
                pending = _read_profiled_statement(
                    store=self.store,
                    record="claim_bridge_pending",
                    ref=bridge_result.pending_ref,
                    model=ClaimBridgePendingStatement,
                )
                dependency = _read_profiled_statement(
                    store=self.store,
                    record="claim_dependency_denominator",
                    ref=bridge_result.dependency_denominator_ref,
                    model=ClaimDependencyDenominatorReceipt,
                )
                next_ledger = _load_append_only_claim_ledger(
                    self.store,
                    bridge_result.next_ledger_ref,
                )
                next_ledger_raw = _read_exact_artifact(
                    store=self.store,
                    ref=bridge_result.next_ledger_ref,
                    expected_kind=CLAIM_LEDGER_V2_KIND,
                    expected_media_type="application/json",
                    expected_schema=artifacts.SchemaInfo(
                        name=CLAIM_LEDGER_V2_SCHEMA_NAME,
                        version=CLAIM_LEDGER_V2_SCHEMA_VERSION,
                    ),
                )
                from polisyos.scientist.governance.continuous.lifecycle_bridge import (
                    LIFECYCLE_BRIDGE_RESULT_KIND,
                    LIFECYCLE_BRIDGE_RESULT_SCHEMA_NAME,
                    LIFECYCLE_BRIDGE_RESULT_SCHEMA_VERSION,
                    LifecycleBridgeResult,
                )

                lifecycle_raw = _read_exact_artifact(
                    store=self.store,
                    ref=bridge_result.lifecycle_result_ref,
                    expected_kind=LIFECYCLE_BRIDGE_RESULT_KIND,
                    expected_media_type="application/json",
                    expected_schema=artifacts.SchemaInfo(
                        name=LIFECYCLE_BRIDGE_RESULT_SCHEMA_NAME,
                        version=LIFECYCLE_BRIDGE_RESULT_SCHEMA_VERSION,
                    ),
                )
                lifecycle_result = LifecycleBridgeResult.model_validate(
                    from_canonical_bytes(lifecycle_raw)
                )
                if (
                    not isinstance(pending, ClaimBridgePendingStatement)
                    or not isinstance(dependency, ClaimDependencyDenominatorReceipt)
                    or bridge_result.owner_key != head.statement.owner_key
                    or bridge_result.pending_content_hash
                    != c4_semantic_digest("claim_bridge_pending", pending)
                    or pending.target_mapping_ref != bridge_result.dependency_denominator_ref
                    or pending.target_mapping_content_hash
                    != bridge_result.dependency_denominator_content_hash
                    or bridge_result.dependency_denominator_content_hash
                    != c4_semantic_digest("claim_dependency_denominator", dependency)
                    or dependency.ledger_artifact_ref != bridge_result.prior_ledger_ref
                    or dependency.ledger_raw_cas_hash != bridge_result.prior_ledger_content_hash
                    or dependency.ordered_affected_claim_ids
                    != bridge_result.ordered_affected_claim_ids
                    or bridge_result.batch_receipt_ref != pending.batch_receipt_ref
                    or bridge_result.batch_receipt_content_hash
                    != pending.batch_receipt_content_hash
                    or bridge_result.decision_packet_ref != pending.decision_packet_ref
                    or bridge_result.decision_packet_ref != basis.decision_packet_ref
                    or bridge_result.decision_packet_content_hash
                    != pending.decision_packet_content_hash
                    or bridge_result.decision_packet_content_hash
                    != basis.decision_packet_content_hash
                    or bridge_result.requested_query_context_ref
                    != pending.requested_query_context_ref
                    or bridge_result.ordered_affected_claim_ids
                    != pending.ordered_affected_claim_ids
                    or bridge_result.prior_ledger_ref != prior_ledger_ref
                    or bridge_result.prior_ledger_content_hash != prior_ledger_hash
                    or _raw_content_hash(lifecycle_raw)
                    != bridge_result.lifecycle_result_content_hash
                    or _raw_content_hash(next_ledger_raw) != bridge_result.next_ledger_content_hash
                    or lifecycle_result.decision_packet_ref != bridge_result.decision_packet_ref
                    or lifecycle_result.original_claim_ledger_ref != bridge_result.prior_ledger_ref
                    or lifecycle_result.updated_ledger != next_ledger
                ):
                    raise ValueError("claim_head_bridge_closure_mismatch")
                prior_ledger_ref = bridge_result.next_ledger_ref
                prior_ledger_hash = bridge_result.next_ledger_content_hash
                last_ledger = next_ledger
            if (
                prior_ledger_ref != head.statement.ledger_artifact_ref
                or prior_ledger_hash != head.statement.ledger_raw_cas_hash
                or last_ledger != current_ledger
            ):
                raise ValueError("claim_head_ledger_chain_mismatch")
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_head_content_mismatch",
            )

        retained_verifier = getattr(self.issuance_verifier, "verify_retained_exact", None)
        if not callable(retained_verifier):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="not_established",
                code="claim_head_issuance_unverified",
            )
        try:
            verified = retained_verifier(
                store=self.store,
                root_receipt_ref=head.statement.root_receipt_ref,
                root_receipt_content_hash=head.statement.root_receipt_content_hash,
                expected_owner_key=head.statement.owner_key,
                verifier_receipt_ref=head.statement.issuance_verifier_receipt_ref,
                verifier_receipt_content_hash=(
                    head.statement.issuance_verifier_receipt_content_hash
                ),
            )
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="not_established",
                code="claim_head_issuance_unverified",
            )
        if isinstance(verified, ClaimLedgerIssuanceNonReceipt):
            return ClaimLedgerHeadResolutionNonReceipt(
                status=verified.status,
                code="claim_head_issuance_unverified",
            )
        if (
            verified.root.root_receipt_ref != head.statement.root_receipt_ref
            or verified.root.root_receipt_content_hash != head.statement.root_receipt_content_hash
            or verified.root.statement != root
            or verified.verifier_receipt_ref != head.statement.issuance_verifier_receipt_ref
            or verified.verifier_receipt_content_hash
            != head.statement.issuance_verifier_receipt_content_hash
            or verified.predicate_class != "independently_reconciled"
        ):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_head_issuance_unverified",
            )
        return None

    def _resolve_owner_key_for_packet(
        self,
        *,
        decision_packet_ref: ArtifactRef,
    ) -> ClaimLedgerOwnerKey | ClaimLedgerHeadResolutionNonReceipt:
        """Resolve exactly one profiled root basis for the durable packet."""

        match: ClaimLedgerOwnerKey | None = None
        match_count = 0
        profile = c4_profile("claim_ledger_root_basis")
        try:

            def inspect_basis(artifact_id: artifacts.ArtifactID) -> None:
                nonlocal match, match_count
                manifest = self.store.get_manifest(artifact_id)
                if manifest.kind != profile.kind or manifest.media_type != profile.media_type:
                    return
                basis = _read_profiled_statement(
                    store=self.store,
                    record="claim_ledger_root_basis",
                    ref=ArtifactRef(
                        artifact_id=artifact_id,
                        kind=manifest.kind,
                        media_type=manifest.media_type,
                    ),
                    model=ClaimLedgerRootBasisStatement,
                )
                if (
                    isinstance(basis, ClaimLedgerRootBasisStatement)
                    and basis.decision_packet_ref == decision_packet_ref
                ):
                    match_count += 1
                    if match is None:
                        match = basis.owner_key

            _consume_complete_claim_store_ids(
                self.store,
                inspect_basis,
                scratch_directory=self.inventory_scratch_directory,
                scratch_max_bytes=self.inventory_scratch_max_bytes,
                resource_profile=self.inventory_resource_profile,
                scratch_slot_id=(
                    "claim-owner-key-"
                    + hashlib.sha256(str(decision_packet_ref.artifact_id).encode()).hexdigest()
                ),
                ordered=True,
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_head_content_mismatch",
            )
        if match_count != 1 or match is None:
            return ClaimLedgerHeadResolutionNonReceipt(
                status="not_established",
                code="claim_head_absent",
            )
        return match

    def persist_candidate_ledger(
        self,
        *,
        ledger: ClaimLedger,
        inputs: tuple[artifacts.InputRef, ...] = (),
    ) -> ArtifactRef:
        """Persist candidate Claim bytes without establishing currentness."""

        from polisyos.scientist.evidence.claims.ledger import _persist_claim_ledger

        return _persist_claim_ledger(
            self.store,
            ledger,
            inputs=list(inputs) if inputs else None,
            return_selected_profile=True,
        )

    def project_candidate_ledger(
        self,
        *,
        ledger: ClaimLedger,
    ) -> ClaimLedgerCandidateProjection:
        """Project candidate data without confusing it with a current head."""

        from polisyos.scientist.evidence.claims.export import (
            _blocked_claim_summary,
            _claim_ledger_summary,
        )

        return ClaimLedgerCandidateProjection(
            ledger_summary=_claim_ledger_summary(ledger),
            blocked_summary=_blocked_claim_summary(ledger),
        )

    def prepare_initial_ledger(
        self,
        *,
        base_claims_ref: ArtifactRef,
        source_artifact_refs: tuple[ArtifactRef, ...],
    ) -> PreparedClaimLedgerInitialization | ClaimLedgerIssuanceNonReceipt:
        """Persist an unadvertised v2 ledger only after exact policy verification."""

        from polisyos.scientist.evidence.claims.audit import (
            _claim_ledger_v2_inputs,
            _persist_append_only_claim_ledger,
        )
        from polisyos.scientist.evidence.claims.ledger import _load_claim_ledger
        from polisyos.scientist.evidence.claims.lifecycle import build_initial_append_only_ledger

        try:
            base_raw = self.store.get_bytes(base_claims_ref)
            base_report = self.store.verify(base_claims_ref)
            base_manifest = self.store.get_manifest(base_claims_ref)
            base_claims = _load_claim_ledger(self.store, base_claims_ref)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerIssuanceNonReceipt(
                status="rejected",
                code="claim_root_issuance_content_mismatch",
            )
        base_content_hash = _raw_content_hash(base_raw)
        from polisyos.scientist.evidence.claims.ledger import (
            CLAIM_LEDGER_KIND,
            CLAIM_LEDGER_SCHEMA_NAME,
            CLAIM_LEDGER_SCHEMA_VERSION,
        )

        if (
            not base_report.ok
            or base_content_hash != str(base_claims_ref.artifact_id)
            or base_claims_ref.kind != CLAIM_LEDGER_KIND
            or base_claims_ref.kind != base_manifest.kind
            or base_claims_ref.media_type != "application/json"
            or base_claims_ref.media_type != base_manifest.media_type
            or base_manifest.artifact_schema
            != artifacts.SchemaInfo(
                name=CLAIM_LEDGER_SCHEMA_NAME,
                version=CLAIM_LEDGER_SCHEMA_VERSION,
            )
        ):
            return ClaimLedgerIssuanceNonReceipt(
                status="rejected",
                code="claim_root_issuance_content_mismatch",
            )
        derivation = ClaimLedgerOwnerKeyDerivationInput(
            base_claims_ref=base_claims_ref,
            base_claims_content_hash=base_content_hash,
            requested_authority_purpose=CLAIM_LEDGER_AUTHORITY_PURPOSE,
        )
        policy = self.policy_resolver.resolve_for(derivation_input=derivation)
        if isinstance(policy, ClaimLedgerIssuanceNonReceipt):
            return policy
        if not self._policy_is_exact(policy=policy, derivation=derivation):
            return ClaimLedgerIssuanceNonReceipt(
                status="rejected",
                code="claim_root_provenance_untrusted",
            )
        owner_key = ClaimLedgerOwnerKey(
            scope_ref=derive_claim_ledger_owner_scope_ref(derivation),
            claim_owner_ref=policy.claim_owner_ref,
            authority_purpose=policy.authority_purpose,
            derivation_input=derivation,
        )
        source_hashes: list[Digest] = []
        try:
            for source_ref in source_artifact_refs:
                raw = self.store.get_bytes(source_ref)
                report = self.store.verify(source_ref)
                manifest = self.store.get_manifest(source_ref)
                if (
                    not report.ok
                    or _raw_content_hash(raw) != str(source_ref.artifact_id)
                    or source_ref.kind != manifest.kind
                    or source_ref.media_type != manifest.media_type
                ):
                    raise ValueError("source_content_mismatch")
                source_hashes.append(_raw_content_hash(raw))
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerIssuanceNonReceipt(
                status="rejected",
                code="claim_root_issuance_content_mismatch",
            )

        append_only = build_initial_append_only_ledger(
            base_claims,
            actor_id="scientist.claims.owner",
            reason="Prepared candidate Claim Ledger under an independently verified policy.",
            base_ledger_ref=base_claims_ref,
            retention_policy={"max_events": 500},
        )
        initial_ledger_ref = _persist_append_only_claim_ledger(
            self.store,
            append_only,
            inputs=_claim_ledger_v2_inputs(
                base_ledger_ref=base_claims_ref,
                source_artifact_refs=source_artifact_refs,
            ),
            return_selected_profile=True,
        )
        initial_ledger_raw_hash: Digest = str(initial_ledger_ref.artifact_id)
        statement = ClaimLedgerPreparationStatement(
            owner_key=owner_key,
            base_claims_ref=base_claims_ref,
            base_claims_content_hash=base_content_hash,
            source_artifact_refs=source_artifact_refs,
            source_artifact_content_hashes=tuple(source_hashes),
            initialization_policy_ref=policy.policy_ref,
            initialization_policy_content_hash=policy.policy_content_hash,
            initialization_policy_verifier_provenance_ref=policy.verifier_provenance_ref,
            initial_ledger_ref=initial_ledger_ref,
            initial_ledger_content_hash=initial_ledger_raw_hash,
        )
        preparation_ref, preparation_hash = _persist_profiled_statement(
            store=self.store,
            record="claim_ledger_preparation",
            value=statement,
        )
        return PreparedClaimLedgerInitialization(
            preparation_ref=preparation_ref,
            preparation_content_hash=preparation_hash,
            owner_key=owner_key,
            initial_ledger_ref=initial_ledger_ref,
            initial_ledger_content_hash=initial_ledger_raw_hash,
        )

    def _policy_is_exact(
        self,
        *,
        policy: _VerifiedClaimLedgerInitializationPolicy,
        derivation: ClaimLedgerOwnerKeyDerivationInput,
    ) -> bool:
        if (
            policy.authority_purpose != derivation.requested_authority_purpose
            or policy.predicate_class != "independently_reconciled"
        ):
            return False
        try:
            policy_raw = _read_exact_artifact(
                store=self.store,
                ref=policy.policy_ref,
            )
            provenance_raw = _read_exact_artifact(
                store=self.store,
                ref=policy.verifier_provenance_ref,
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return False
        return (
            _raw_content_hash(policy_raw) == policy.policy_content_hash
            and policy.policy_content_hash == str(policy.policy_ref.artifact_id)
            and _raw_content_hash(provenance_raw) == str(policy.verifier_provenance_ref.artifact_id)
        )

    def finalize_initial_root(
        self,
        *,
        preparation_ref: ArtifactRef,
        decision_packet_ref: ArtifactRef,
    ) -> ClaimLedgerHeadAdvanceReceipt | ClaimLedgerIssuanceNonReceipt:
        if (
            self.root_issuer is None
            or self.issuance_verifier is None
            or not callable(getattr(self.issuance_verifier, "verify_and_persist_exact", None))
            or self.head_index_root is None
            or self.decision_packets is None
            or self.independent_walk is None
        ):
            return ClaimLedgerIssuanceNonReceipt(
                status="not_established",
                code="claim_root_issuance_not_established",
            )
        try:
            preparation = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_preparation",
                ref=preparation_ref,
                model=ClaimLedgerPreparationStatement,
            )
            if not isinstance(preparation, ClaimLedgerPreparationStatement):
                raise ValueError("claim_preparation_type_mismatch")
            derivation = preparation.owner_key.derivation_input
            if derivation is None:
                raise ValueError("claim_preparation_owner_derivation_missing")
            preparation_hash = c4_semantic_digest("claim_ledger_preparation", preparation)
            packet_row = _packet_root_row(store=self.store, packet_ref=decision_packet_ref)
            if (
                packet_row is None
                or packet_row.ledger_artifact_ref != preparation.initial_ledger_ref
            ):
                raise ValueError("claim_root_packet_ledger_binding_mismatch")
            if packet_row.ledger_raw_cas_hash != preparation.initial_ledger_content_hash:
                raise ValueError("claim_root_packet_ledger_hash_mismatch")
            policy = self.policy_resolver.resolve_for(derivation_input=derivation)
            if not isinstance(policy, _VerifiedClaimLedgerInitializationPolicy):
                return policy
            if (
                not self._policy_is_exact(
                    policy=policy,
                    derivation=derivation,
                )
                or policy.policy_ref != preparation.initialization_policy_ref
                or policy.policy_content_hash != preparation.initialization_policy_content_hash
                or policy.verifier_provenance_ref
                != preparation.initialization_policy_verifier_provenance_ref
                or policy.claim_owner_ref != preparation.owner_key.claim_owner_ref
            ):
                raise ValueError("claim_root_policy_binding_mismatch")
            inventory = RepositoryClaimLedgerRootInventory(
                store=self.store,
                decision_packets=self.decision_packets,
                independent_walk=self.independent_walk,
                issuance_evidence=self.issuance_evidence,
                inventory_scratch_directory=self.inventory_scratch_directory,
                inventory_scratch_max_bytes=self.inventory_scratch_max_bytes,
                inventory_resource_profile=self.inventory_resource_profile,
            )
            denominator, denominator_ref, denominator_content_hash = (
                inventory.resolve_complete_roots(
                    selected_packet_ref=(
                        decision_packet_ref if decision_packet_ref.manifest_profile_sha256 else None
                    ),
                )
            )
            exact_rows = tuple(
                assessment
                for assessment in denominator.assessments
                if assessment.decision_packet_ref == decision_packet_ref
                and assessment.ledger_artifact_ref == preparation.initial_ledger_ref
            )
            if len(exact_rows) != 1:
                raise _ClaimRootDenominatorMismatch("claim_root_denominator_target_missing")
            packet_raw = self.store.get_bytes(decision_packet_ref)
            basis = ClaimLedgerRootBasisStatement(
                owner_key=preparation.owner_key,
                preparation_ref=preparation_ref,
                preparation_content_hash=preparation_hash,
                decision_packet_ref=decision_packet_ref,
                decision_packet_content_hash=_raw_content_hash(packet_raw),
                initial_ledger_ref=preparation.initial_ledger_ref,
                initial_ledger_content_hash=preparation.initial_ledger_content_hash,
                denominator_receipt_ref=denominator_ref,
                denominator_receipt_content_hash=denominator_content_hash,
            )
            basis_ref, basis_content_hash = _persist_profiled_statement(
                store=self.store,
                record="claim_ledger_root_basis",
                value=basis,
            )
            issuance = self.root_issuer.issue_exact(
                basis_ref=basis_ref,
                basis_content_hash=basis_content_hash,
                policy=policy,
            )
            if isinstance(issuance, ClaimLedgerIssuanceNonReceipt):
                return issuance
            if not self._issuance_evidence_is_exact(
                issuance=issuance,
                basis_ref=basis_ref,
                basis_content_hash=basis_content_hash,
                policy=policy,
            ):
                raise ValueError("claim_root_issuance_evidence_mismatch")
            root = ClaimLedgerRootStatement(
                root_identity=basis_content_hash,
                basis_ref=basis_ref,
                basis_content_hash=basis_content_hash,
                issuance_evidence_ref=issuance.evidence_ref,
                issuance_evidence_content_hash=issuance.evidence_content_hash,
                issuance_verifier_provenance_ref=issuance.verifier_provenance_ref,
            )
            root_ref, root_content_hash = _persist_profiled_statement(
                store=self.store,
                record="claim_ledger_root",
                value=root,
            )
            verified = self.issuance_verifier.verify_and_persist_exact(
                root_receipt_ref=root_ref,
                expected_owner_key=preparation.owner_key,
            )
            if isinstance(verified, ClaimLedgerIssuanceNonReceipt):
                return verified
            if (
                verified.root.root_receipt_ref != root_ref
                or verified.root.root_receipt_content_hash != root_content_hash
                or verified.root.statement != root
                or verified.predicate_class != "independently_reconciled"
            ):
                raise ValueError("claim_root_verifier_result_mismatch")
            head_statement = ClaimLedgerHeadStatement(
                root_identity=root.root_identity,
                root_receipt_ref=root_ref,
                root_receipt_content_hash=root_content_hash,
                owner_key=preparation.owner_key,
                ledger_artifact_ref=preparation.initial_ledger_ref,
                ledger_raw_cas_hash=preparation.initial_ledger_content_hash,
                generation=0,
                predecessor_head_ref=None,
                bridge_result_refs=(),
                issuance_verifier_receipt_ref=verified.verifier_receipt_ref,
                issuance_verifier_receipt_content_hash=verified.verifier_receipt_content_hash,
            )
            head_ref, head_content_hash = _persist_profiled_statement(
                store=self.store,
                record="claim_ledger_head",
                value=head_statement,
            )
            return self._head_cas().advance(
                owner_key=preparation.owner_key,
                expected_prior_head_ref=None,
                new_head=PersistedClaimLedgerHead(
                    head_ref=head_ref,
                    head_content_hash=head_content_hash,
                    statement=head_statement,
                ),
                permit=_CLAIM_LEDGER_MUTATION_PERMIT,
            )
        except _ClaimRootSelectedPacketViewNotEstablished:
            return ClaimLedgerIssuanceNonReceipt(
                status="not_established",
                code="claim_root_selected_packet_view_not_established",
            )
        except _ClaimRootFilesystemIdentityNotEstablished:
            return ClaimLedgerIssuanceNonReceipt(
                status="not_established",
                code="claim_root_filesystem_identity_not_established",
            )
        except _ClaimRootDenominatorMismatch:
            return ClaimLedgerIssuanceNonReceipt(
                status="rejected",
                code="claim_root_denominator_mismatch",
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerIssuanceNonReceipt(
                status="rejected",
                code="claim_root_issuance_content_mismatch",
            )

    def _issuance_evidence_is_exact(
        self,
        *,
        issuance: ClaimLedgerRootIssuanceEvidence,
        basis_ref: ArtifactRef,
        basis_content_hash: Digest,
        policy: _VerifiedClaimLedgerInitializationPolicy,
    ) -> bool:
        if (
            issuance.basis_ref != basis_ref
            or issuance.basis_content_hash != basis_content_hash
            or issuance.initialization_policy_ref != policy.policy_ref
            or issuance.initialization_policy_content_hash != policy.policy_content_hash
            or issuance.verifier_provenance_ref != policy.verifier_provenance_ref
        ):
            return False
        try:
            raw = self.store.get_bytes(issuance.evidence_ref)
            report = self.store.verify(issuance.evidence_ref)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return False
        return (
            report.ok
            and _raw_content_hash(raw) == issuance.evidence_content_hash
            and issuance.evidence_content_hash == str(issuance.evidence_ref.artifact_id)
        )

    def resolve_current(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
    ) -> PersistedClaimLedgerHead | ClaimLedgerHeadResolutionNonReceipt:
        if self.head_index_root is None or self.issuance_verifier is None:
            return ClaimLedgerHeadResolutionNonReceipt(
                status="not_established",
                code="claim_head_absent",
            )
        current = self._head_cas().resolve(owner_key=owner_key)
        if isinstance(current, ClaimLedgerHeadResolutionNonReceipt):
            return current
        return current

    def resolve_current_for_packet(
        self,
        *,
        decision_packet_ref: ArtifactRef,
    ) -> PacketBoundClaimLedgerSnapshot | ClaimLedgerHeadResolutionNonReceipt:
        """Read exact packet-bound source and its audience view under one owner lock."""
        from polisyos.scientist.evidence.claims.audit import _load_append_only_claim_ledger
        from polisyos.scientist.evidence.claims.export import _format_resolved_claim_ledger

        if self.head_index_root is None or self.issuance_verifier is None:
            return ClaimLedgerHeadResolutionNonReceipt(
                status="not_established", code="claim_head_absent"
            )
        owner_key = self._resolve_owner_key_for_packet(decision_packet_ref=decision_packet_ref)
        if isinstance(owner_key, ClaimLedgerHeadResolutionNonReceipt):
            return owner_key

        def snapshot_locked(current: PersistedClaimLedgerHead) -> PacketBoundClaimLedgerSnapshot:
            root = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_root",
                ref=current.statement.root_receipt_ref,
                model=ClaimLedgerRootStatement,
            )
            if not isinstance(root, ClaimLedgerRootStatement):
                raise ValueError("claim_packet_snapshot_root_mismatch")
            basis = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_root_basis",
                ref=root.basis_ref,
                model=ClaimLedgerRootBasisStatement,
            )
            if (
                not isinstance(basis, ClaimLedgerRootBasisStatement)
                or basis.decision_packet_ref != decision_packet_ref
                or basis.owner_key != current.statement.owner_key
            ):
                raise ValueError("claim_packet_snapshot_root_mismatch")
            ledger = _load_append_only_claim_ledger(
                self.store, current.statement.ledger_artifact_ref
            )
            # Inventory reconciliation can be lengthy. Do it before taking
            # the source journal's write lock so a holder's withdrawal can
            # take effect while we prepare the protected projection.
            observed_batches = _snapshot_completed_epoch_batches(
                self.completed_batches, store=self.store
            )
            pending = _resolve_claim_pending_projection(
                store=self.store,
                current=current,
                observed_batches=observed_batches,
                scratch_directory=self.inventory_scratch_directory,
                scratch_max_bytes=self.inventory_scratch_max_bytes,
                resource_profile=self.inventory_resource_profile,
                checkpoint_policy=self.pending_checkpoint_policy,
            )
            unresolved_sources = _unresolved_claim_sources(self.store, ledger)
            with (
                _hold_reconciled_epoch_snapshot(
                    owner=self.completed_batches, observed=observed_batches, store=self.store
                ),
                _hold_current_claim_source_rights(
                    store=self.store,
                    ledger=ledger,
                    rights=self.source_rights,
                    audience=ClaimExportAudience.PUBLIC,
                ),
            ):
                public_export = _format_resolved_claim_ledger(
                    ledger,
                    unresolved_sources=unresolved_sources,
                    audience=ClaimExportAudience.PUBLIC,
                    pending_projection=pending,
                )
                return PacketBoundClaimLedgerSnapshot(
                    decision_packet_ref=decision_packet_ref,
                    decision_packet_content_hash=basis.decision_packet_content_hash,
                    head=current,
                    ledger=ledger,
                    public_export=public_export,
                    current_head_projection=project_claim_ledger_current_head(
                        head=current, claim_export=public_export
                    ),
                )

        return self._head_cas().export_locked(owner_key=owner_key, formatter=snapshot_locked)

    def verify_historical_packet_snapshot(
        self,
        *,
        snapshot: PacketBoundClaimLedgerSnapshot,
        selected_public_claim_ids: tuple[str, ...] | None = None,
    ) -> AppendOnlyClaimLedger | ClaimLedgerHeadResolutionNonReceipt:
        """Recompute immutable source authority independently of a publisher's snapshot.

        This initial-root profile verifies the retained root/head/ledger and intrinsic Claim and
        lifecycle visibility. It does not establish that the head was current
        at a past time or that no pending obligations then existed. No supplied
        PUBLIC export or currentness assertion participates in this result. When an
        exact subset is selected, visibility is established only for those claims.
        """
        from polisyos.scientist.evidence.claims.audit import _load_append_only_claim_ledger
        from polisyos.scientist.evidence.claims.export import _format_resolved_claim_ledger

        try:
            if type(snapshot) is not PacketBoundClaimLedgerSnapshot:
                raise ValueError("claim_historical_snapshot_type_mismatch")
            statement = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_head",
                ref=snapshot.head.head_ref,
                model=ClaimLedgerHeadStatement,
            )
            if statement != snapshot.head.statement:
                raise ValueError("claim_historical_head_mismatch")
            # Epoch bridge artifacts currently receive content joins rather
            # than independent completed-evidence, mapping and reducer replay.
            # This reader admits only the initial immutable root until that
            # transition verifier exists. Existing live consumers are unchanged.
            if (
                statement.generation != 0
                or statement.bridge_result_refs
                or statement.predecessor_head_ref is not None
            ):
                return ClaimLedgerHeadResolutionNonReceipt(
                    status="rejected",
                    code="claim_historical_transition_profile_unsupported",
                )
            verified = self._verify_closed_head(snapshot.head)
            if verified is not None:
                return verified
            root = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_root",
                ref=snapshot.head.statement.root_receipt_ref,
                model=ClaimLedgerRootStatement,
            )
            if not isinstance(root, ClaimLedgerRootStatement):
                raise ValueError("claim_historical_root_mismatch")
            basis = _read_profiled_statement(
                store=self.store,
                record="claim_ledger_root_basis",
                ref=root.basis_ref,
                model=ClaimLedgerRootBasisStatement,
            )
            if (
                not isinstance(basis, ClaimLedgerRootBasisStatement)
                or basis.decision_packet_ref != snapshot.decision_packet_ref
                or basis.decision_packet_content_hash != snapshot.decision_packet_content_hash
                or basis.owner_key != snapshot.head.statement.owner_key
            ):
                raise ValueError("claim_historical_packet_mismatch")
            ledger = _load_append_only_claim_ledger(
                self.store, snapshot.head.statement.ledger_artifact_ref
            )
            if ledger != snapshot.ledger:
                raise ValueError("claim_historical_ledger_mismatch")
            # Evaluate only the formatter's intrinsic ledger/lifecycle rules.
            # The neutral pending input is a counterfactual evaluation context,
            # not evidence of historical absence. Its currentness metadata is
            # deliberately discarded; only the native verified ledger leaves.
            # The historic rule replay remains distinct from permission to
            # read source-bound material today.
            with _hold_current_claim_source_rights(
                store=self.store,
                ledger=ledger,
                rights=self.source_rights,
                audience=ClaimExportAudience.PUBLIC,
            ):
                intrinsic = _format_resolved_claim_ledger(
                    ledger,
                    audience=ClaimExportAudience.PUBLIC,
                    pending_projection=ClaimBridgePendingProjection(
                        completed_batch_denominator_established=True,
                    ),
                )
                if selected_public_claim_ids is None:
                    visible = bool(ledger.current_claims) and not intrinsic.omitted_claim_ids
                else:
                    selected = set(selected_public_claim_ids)
                    intrinsic_visible = {
                        claim.claim_id for claim in intrinsic.claims if claim.visible
                    }
                    visible = (
                        bool(selected)
                        and len(selected) == len(selected_public_claim_ids)
                        and selected <= intrinsic_visible
                    )
                if not visible:
                    raise ValueError("claim_historical_intrinsic_visibility_rejected")
                return ledger
        except _ClaimSourceRightsUnavailable:
            return ClaimLedgerHeadResolutionNonReceipt(
                status="not_established", code="claim_source_rights_unavailable"
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_head_content_mismatch",
            )

    def advance_verified_batch(
        self,
        *,
        verified_batch: _VerifiedCompletedEpochValidityBatch,
        decision_packet_ref: ArtifactRef,
    ) -> ClaimLifecycleBridgeAuthorityResult:
        owner_key = self._resolve_owner_key_for_packet(
            decision_packet_ref=decision_packet_ref,
        )
        if isinstance(owner_key, ClaimLedgerHeadResolutionNonReceipt):
            return ClaimLifecycleBridgeNonReceipt(
                code="claim_head_absent",
                decisive_evidence_refs=(
                    verified_batch.evidence.batch_receipt_ref,
                    decision_packet_ref,
                ),
            )
        try:
            packet_row = _resolve_decision_packet_claim_ledger(
                store=self.store,
                packet_ref=decision_packet_ref,
            )
            receipt = verified_batch.evidence.receipt
            packet_id = str(decision_packet_ref.artifact_id)
            expected_targets = tuple(
                target for target in receipt.targets if target.packet_ref == packet_id
            )
            if (
                packet_id not in receipt.affected_packet_refs
                or not expected_targets
                or verified_batch.targets != expected_targets
            ):
                raise ValueError("claim_batch_packet_target_binding_mismatch")
            raw_receipt = _read_exact_artifact(
                store=self.store,
                ref=verified_batch.evidence.batch_receipt_ref,
                expected_kind="scientist.decision_validity_epoch_batch_receipt",
                expected_media_type="application/json",
            )
            if (
                raw_receipt != verified_batch.evidence.receipt_bytes
                or _raw_content_hash(raw_receipt)
                != verified_batch.evidence.batch_receipt_content_hash
                or core_contracts.EpochValidityBatchReceipt.model_validate(
                    from_canonical_bytes(raw_receipt)
                )
                != receipt
            ):
                raise ValueError("claim_batch_evidence_binding_mismatch")

            def persist_pending(
                current: PersistedClaimLedgerHead,
            ) -> PersistedClaimBridgePending:
                nonlocal verified_batch
                existing = self._find_applied_batch(
                    current=current,
                    verified_batch=verified_batch,
                    decision_packet_ref=decision_packet_ref,
                )
                if existing is not None:
                    raise _ClaimBatchAlreadyApplied(existing)
                if verified_batch.mapping_status == "resolved":
                    # Caller-selected mappings can race a head advance and can
                    # be incomplete even if their DTO is well formed. Derive
                    # this generation's complete mapping under the owner lock.
                    # A registry selected by another authority is not silently
                    # replaced with this owner's default. Keep it unresolved.
                    supplied = verified_batch.dependency_denominator
                    mapping = None
                    if (
                        supplied is not None
                        and supplied.registry_content_hash
                        == _DEFAULT_DEPENDENCY_REGISTRY_CONTENT_HASH
                    ):
                        mapping = _recompute_claim_batch_mapping(
                            store=self.store,
                            batch_ref=verified_batch.evidence.batch_receipt_ref,
                            batch_content_hash=verified_batch.evidence.batch_receipt_content_hash,
                            packet_ref=decision_packet_ref,
                            query_context_ref=receipt.requested_query_context_ref,
                            ledger_ref=current.statement.ledger_artifact_ref,
                        )
                    if isinstance(mapping, tuple):
                        denominator, mapping_ref, mapping_hash = mapping
                        status: Literal["resolved", "unresolved"] = (
                            "unresolved"
                            if denominator.unresolved_requested_dependency_keys()
                            else "resolved"
                        )
                        verified_batch = replace(
                            verified_batch,
                            dependency_denominator=denominator,
                            target_mapping_ref=mapping_ref,
                            target_mapping_content_hash=mapping_hash,
                            mapping_status=status,
                        )
                    else:
                        verified_batch = replace(
                            verified_batch, dependency_denominator=None, mapping_status="unresolved"
                        )
                denominator = verified_batch.dependency_denominator
                affected_claim_ids = (
                    denominator.ordered_affected_claim_ids
                    if verified_batch.mapping_status == "resolved" and denominator is not None
                    else ()
                )
                return _persist_claim_bridge_pending(
                    store=self.store,
                    statement=ClaimBridgePendingStatement(
                        batch_receipt_ref=(verified_batch.evidence.batch_receipt_ref),
                        batch_receipt_content_hash=(
                            verified_batch.evidence.batch_receipt_content_hash
                        ),
                        decision_packet_ref=decision_packet_ref,
                        decision_packet_content_hash=(packet_row.decision_packet_content_hash),
                        requested_query_context_ref=(
                            verified_batch.evidence.receipt.requested_query_context_ref
                        ),
                        target_mapping_ref=verified_batch.target_mapping_ref,
                        target_mapping_content_hash=(verified_batch.target_mapping_content_hash),
                        ordered_affected_claim_ids=affected_claim_ids,
                        expected_head_ref=current.head_ref,
                        mapping_status=verified_batch.mapping_status,
                        limitation_code=(
                            "claim_target_denominator_unresolved"
                            if verified_batch.mapping_status == "unresolved"
                            else None
                        ),
                    ),
                )

            try:
                frozen = self._head_cas().freeze_pending(
                    owner_key=owner_key,
                    permit=_CLAIM_LEDGER_MUTATION_PERMIT,
                    persist_pending=persist_pending,
                )
            except _ClaimBatchAlreadyApplied as already:
                readback = self._head_cas().readback_existing_current(
                    owner_key=owner_key,
                    expected_bridge_result_ref=already.result.bridge_result_ref,
                )
                if isinstance(readback, ClaimLedgerHeadAdvanced):
                    return ClaimLifecycleBridgeAdvanced(
                        bridge_result=already.result,
                        head_advance=readback,
                    )
                return ClaimLifecycleBridgeNonReceipt(
                    code="claim_head_conflict",
                    decisive_evidence_refs=(
                        verified_batch.evidence.batch_receipt_ref,
                        decision_packet_ref,
                        already.result.bridge_result_ref,
                    ),
                )
            if isinstance(frozen, ClaimLedgerHeadResolutionNonReceipt):
                return ClaimLifecycleBridgeNonReceipt(
                    code=(
                        "claim_head_absent"
                        if frozen.code == "claim_head_absent"
                        else "claim_batch_evidence_rejected"
                    ),
                    decisive_evidence_refs=(
                        verified_batch.evidence.batch_receipt_ref,
                        decision_packet_ref,
                    ),
                )
            current, pending = frozen
            if verified_batch.mapping_status == "unresolved":
                return ClaimLifecycleBridgeNonReceipt(
                    code="claim_target_denominator_unresolved",
                    pending=pending,
                    decisive_evidence_refs=(
                        verified_batch.evidence.batch_receipt_ref,
                        decision_packet_ref,
                        verified_batch.target_mapping_ref,
                    ),
                )

            from polisyos.scientist.evidence.claims.audit import (
                _claim_ledger_v2_inputs,
                _load_append_only_claim_ledger,
                _persist_append_only_claim_ledger,
            )
            from polisyos.scientist.governance.continuous.lifecycle_bridge import (
                _apply_verified_epoch_batch_to_claim_lifecycle,
                persist_lifecycle_bridge_result,
            )

            prior_ledger = _load_append_only_claim_ledger(
                self.store,
                current.statement.ledger_artifact_ref,
            )
            lifecycle_result = _apply_verified_epoch_batch_to_claim_lifecycle(
                ledger=prior_ledger,
                verified_batch=verified_batch,
                decision_packet_ref=decision_packet_ref,
                original_claim_ledger_ref=current.statement.ledger_artifact_ref,
                actor_id="decision_validity_epoch_bridge",
            )
            next_ledger_ref = _persist_append_only_claim_ledger(
                self.store,
                lifecycle_result.updated_ledger,
                inputs=_claim_ledger_v2_inputs(
                    base_ledger_ref=current.statement.ledger_artifact_ref,
                    source_artifact_refs=(
                        verified_batch.evidence.batch_receipt_ref,
                        verified_batch.target_mapping_ref,
                    ),
                ),
                return_selected_profile=True,
            )
            lifecycle_result_ref = persist_lifecycle_bridge_result(
                self.store,
                lifecycle_result,
            )
            bridge_statement = ClaimLifecycleBridgeResultStatement(
                owner_key=owner_key,
                batch_receipt_ref=verified_batch.evidence.batch_receipt_ref,
                batch_receipt_content_hash=(verified_batch.evidence.batch_receipt_content_hash),
                decision_packet_ref=decision_packet_ref,
                decision_packet_content_hash=packet_row.decision_packet_content_hash,
                requested_query_context_ref=(
                    verified_batch.evidence.receipt.requested_query_context_ref
                ),
                pending_ref=pending.pending_ref,
                pending_content_hash=pending.pending_content_hash,
                dependency_denominator_ref=verified_batch.target_mapping_ref,
                dependency_denominator_content_hash=(verified_batch.target_mapping_content_hash),
                lifecycle_result_ref=lifecycle_result_ref,
                lifecycle_result_content_hash=str(lifecycle_result_ref.artifact_id),
                prior_ledger_ref=current.statement.ledger_artifact_ref,
                prior_ledger_content_hash=current.statement.ledger_raw_cas_hash,
                next_ledger_ref=next_ledger_ref,
                next_ledger_content_hash=str(next_ledger_ref.artifact_id),
                ordered_affected_claim_ids=pending.statement.ordered_affected_claim_ids,
            )
            bridge_result_ref, bridge_result_content_hash = _persist_profiled_statement(
                store=self.store,
                record="claim_bridge_result",
                value=bridge_statement,
            )
            bridge_result = PersistedClaimLifecycleBridgeResult(
                bridge_result_ref=bridge_result_ref,
                bridge_result_content_hash=bridge_result_content_hash,
                statement=bridge_statement,
            )
            next_head_statement = ClaimLedgerHeadStatement(
                root_identity=current.statement.root_identity,
                root_receipt_ref=current.statement.root_receipt_ref,
                root_receipt_content_hash=current.statement.root_receipt_content_hash,
                owner_key=owner_key,
                ledger_artifact_ref=next_ledger_ref,
                ledger_raw_cas_hash=str(next_ledger_ref.artifact_id),
                generation=current.statement.generation + 1,
                predecessor_head_ref=current.head_ref,
                bridge_result_refs=(
                    *current.statement.bridge_result_refs,
                    bridge_result_ref,
                ),
                issuance_verifier_receipt_ref=(current.statement.issuance_verifier_receipt_ref),
                issuance_verifier_receipt_content_hash=(
                    current.statement.issuance_verifier_receipt_content_hash
                ),
            )
            next_head_ref, next_head_content_hash = _persist_profiled_statement(
                store=self.store,
                record="claim_ledger_head",
                value=next_head_statement,
            )
            head_advance = self._head_cas().advance(
                owner_key=owner_key,
                expected_prior_head_ref=current.head_ref,
                new_head=PersistedClaimLedgerHead(
                    head_ref=next_head_ref,
                    head_content_hash=next_head_content_hash,
                    statement=next_head_statement,
                ),
                permit=_CLAIM_LEDGER_MUTATION_PERMIT,
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLifecycleBridgeNonReceipt(
                code="claim_batch_evidence_rejected",
                pending=locals().get("pending"),
                decisive_evidence_refs=(
                    verified_batch.evidence.batch_receipt_ref,
                    decision_packet_ref,
                    verified_batch.target_mapping_ref,
                ),
            )
        if isinstance(head_advance, ClaimLedgerHeadAdvanced):
            return ClaimLifecycleBridgeAdvanced(
                bridge_result=bridge_result,
                head_advance=head_advance,
            )
        return ClaimLifecycleBridgeNonReceipt(
            code=(
                "claim_head_conflict"
                if isinstance(head_advance, ClaimLedgerHeadAdvanceConflict)
                else "claim_batch_evidence_rejected"
            ),
            pending=pending,
            decisive_evidence_refs=(
                verified_batch.evidence.batch_receipt_ref,
                decision_packet_ref,
                bridge_result_ref,
            ),
        )

    def _find_applied_batch(
        self,
        *,
        current: PersistedClaimLedgerHead,
        verified_batch: _VerifiedCompletedEpochValidityBatch,
        decision_packet_ref: ArtifactRef,
    ) -> PersistedClaimLifecycleBridgeResult | None:
        from polisyos.scientist.evidence.claims.owner_events import OWNER_EVENT_BRIDGE_KIND

        matches: list[PersistedClaimLifecycleBridgeResult] = []
        for bridge_ref in current.statement.bridge_result_refs:
            if bridge_ref.kind == OWNER_EVENT_BRIDGE_KIND:
                # Owner-event bridges never settle Decision Validity batch pending state.
                continue
            statement = _read_profiled_statement(
                store=self.store,
                record="claim_bridge_result",
                ref=bridge_ref,
                model=ClaimLifecycleBridgeResultStatement,
            )
            if not isinstance(statement, ClaimLifecycleBridgeResultStatement):
                raise ValueError("claim_bridge_result_type_mismatch")
            if (
                statement.batch_receipt_ref == verified_batch.evidence.batch_receipt_ref
                and statement.batch_receipt_content_hash
                == verified_batch.evidence.batch_receipt_content_hash
                and statement.decision_packet_ref == decision_packet_ref
                and statement.requested_query_context_ref
                == verified_batch.evidence.receipt.requested_query_context_ref
            ):
                matches.append(
                    PersistedClaimLifecycleBridgeResult(
                        bridge_result_ref=bridge_ref,
                        bridge_result_content_hash=c4_semantic_digest(
                            "claim_bridge_result",
                            statement,
                        ),
                        statement=statement,
                    )
                )
        if len(matches) > 1:
            raise ValueError("claim_batch_applied_more_than_once")
        return matches[0] if matches else None

    def produce_owner_event_candidate(
        self,
        *,
        monitor_event_ref: ArtifactRef,
        predecessor_claim_id: str,
        successor_claim_ref: ArtifactRef,
        effective_at: datetime,
    ) -> ArtifactRef | ClaimLedgerHeadResolutionNonReceipt:
        """Bind a resolved monitor request to this owner's current ledger without signing."""

        from polisyos.scientist.evidence.claims.owner_events import (
            produce_claim_supersession_owner_event,
        )
        from polisyos.scientist.governance.continuous.monitors import (
            resolve_governance_monitor_event,
        )

        try:
            monitor = resolve_governance_monitor_event(self.store, monitor_event_ref).event
            owner_key = self._resolve_owner_key_for_packet(
                decision_packet_ref=monitor.decision_packet_ref,
            )
            if isinstance(owner_key, ClaimLedgerHeadResolutionNonReceipt):
                return owner_key
            current = self.resolve_current(owner_key=owner_key)
            if isinstance(current, ClaimLedgerHeadResolutionNonReceipt):
                return current
            return produce_claim_supersession_owner_event(
                store=self.store,
                owner_key=owner_key,
                monitor_event_ref=monitor_event_ref,
                prior_ledger_ref=current.statement.ledger_artifact_ref,
                predecessor_claim_id=predecessor_claim_id,
                successor_claim_ref=successor_claim_ref,
                effective_at=effective_at,
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_owner_event_rejected",
            )

    def produce_claim_objection_candidate(
        self,
        *,
        review_packet_ref: ArtifactRef,
        review_decision_ref: ArtifactRef,
        target_claim_id: str,
    ) -> ArtifactRef | ClaimLedgerHeadResolutionNonReceipt:
        """Bind one exact review decision and target to the current owner head."""

        from polisyos.scientist.evidence.claims.owner_events import (
            produce_claim_objection_owner_event,
        )
        from polisyos.scientist.governance.human_review.packets import load_review_packet

        try:
            packet = load_review_packet(self.store, review_packet_ref)
            if packet.decision_packet_ref is None:
                raise ValueError("claim_objection_decision_packet_missing")
            owner_key = self._resolve_owner_key_for_packet(
                decision_packet_ref=packet.decision_packet_ref,
            )
            if isinstance(owner_key, ClaimLedgerHeadResolutionNonReceipt):
                return owner_key
            current = self.resolve_current(owner_key=owner_key)
            if isinstance(current, ClaimLedgerHeadResolutionNonReceipt):
                return current
            return produce_claim_objection_owner_event(
                store=self.store,
                owner_key=owner_key,
                prior_ledger_ref=current.statement.ledger_artifact_ref,
                review_packet_ref=review_packet_ref,
                review_decision_ref=review_decision_ref,
                target_claim_id=target_claim_id,
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_objection_candidate_rejected",
            )

    def append_verified_owner_event(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        owner_event_ref: ArtifactRef,
    ) -> ClaimLedgerHeadAdvanceReceipt:
        """Append a signed exact-prior supersession through the sole head CAS."""

        if self.owner_event_authority is None:
            return ClaimLedgerHeadResolutionNonReceipt(
                status="not_established",
                code="claim_owner_event_authority_unappointed",
            )
        from polisyos.scientist.evidence.claims.audit import (
            _claim_ledger_v2_inputs,
            _load_append_only_claim_ledger,
            _persist_append_only_claim_ledger,
        )
        from polisyos.scientist.evidence.claims.owner_events import (
            OWNER_EVENT_BRIDGE_KIND,
            ClaimSupersessionBridgeStatement,
            apply_claim_supersession_owner_event,
            resolve_claim_supersession_owner_event,
        )

        try:
            current = self.resolve_current(owner_key=owner_key)
            if isinstance(current, ClaimLedgerHeadResolutionNonReceipt):
                return current
            for bridge_ref in current.statement.bridge_result_refs:
                if bridge_ref.kind != OWNER_EVENT_BRIDGE_KIND:
                    continue
                existing = _read_profiled_statement(
                    store=self.store,
                    record="claim_owner_event_bridge",
                    ref=bridge_ref,
                    model=ClaimSupersessionBridgeStatement,
                )
                if (
                    isinstance(existing, ClaimSupersessionBridgeStatement)
                    and existing.owner_event_ref == owner_event_ref
                ):
                    return self._head_cas().readback_existing_current(
                        owner_key=owner_key,
                        expected_bridge_result_ref=bridge_ref,
                    )
            event = resolve_claim_supersession_owner_event(
                store=self.store,
                owner_event_ref=owner_event_ref,
                authority=self.owner_event_authority,
                expected_owner_key=owner_key,
            )
            if (
                event.prior_ledger_ref != current.statement.ledger_artifact_ref
                or event.prior_ledger_content_hash != current.statement.ledger_raw_cas_hash
            ):
                raise ValueError("claim_owner_event_prior_head_mismatch")
            ledger = _load_append_only_claim_ledger(
                self.store,
                current.statement.ledger_artifact_ref,
            )
            updated = apply_claim_supersession_owner_event(
                store=self.store,
                ledger=ledger,
                event=event,
                owner_event_ref=owner_event_ref,
            )
            next_ledger_ref = _persist_append_only_claim_ledger(
                self.store,
                updated,
                inputs=_claim_ledger_v2_inputs(
                    base_ledger_ref=current.statement.ledger_artifact_ref,
                    source_artifact_refs=(owner_event_ref, event.successor_claim_ref),
                ),
                return_selected_profile=True,
            )
            bridge_ref, _ = _persist_profiled_statement(
                store=self.store,
                record="claim_owner_event_bridge",
                value=ClaimSupersessionBridgeStatement(
                    owner_key=owner_key,
                    owner_event_ref=owner_event_ref,
                    owner_event_content_hash=str(owner_event_ref.artifact_id),
                    appointment_ref=self.owner_event_authority.appointment_ref,
                    appointment_content_hash=str(
                        self.owner_event_authority.appointment_ref.artifact_id
                    ),
                    decision_packet_ref=event.decision_packet_ref,
                    prior_ledger_ref=current.statement.ledger_artifact_ref,
                    prior_ledger_content_hash=current.statement.ledger_raw_cas_hash,
                    next_ledger_ref=next_ledger_ref,
                    next_ledger_content_hash=str(next_ledger_ref.artifact_id),
                ),
            )
            next_statement = ClaimLedgerHeadStatement(
                root_identity=current.statement.root_identity,
                root_receipt_ref=current.statement.root_receipt_ref,
                root_receipt_content_hash=current.statement.root_receipt_content_hash,
                owner_key=owner_key,
                ledger_artifact_ref=next_ledger_ref,
                ledger_raw_cas_hash=str(next_ledger_ref.artifact_id),
                generation=current.statement.generation + 1,
                predecessor_head_ref=current.head_ref,
                bridge_result_refs=(*current.statement.bridge_result_refs, bridge_ref),
                issuance_verifier_receipt_ref=current.statement.issuance_verifier_receipt_ref,
                issuance_verifier_receipt_content_hash=(
                    current.statement.issuance_verifier_receipt_content_hash
                ),
            )
            next_ref, next_hash = _persist_profiled_statement(
                store=self.store,
                record="claim_ledger_head",
                value=next_statement,
            )
            return self._head_cas().advance(
                owner_key=owner_key,
                expected_prior_head_ref=current.head_ref,
                new_head=PersistedClaimLedgerHead(
                    head_ref=next_ref,
                    head_content_hash=next_hash,
                    statement=next_statement,
                ),
                permit=_CLAIM_LEDGER_MUTATION_PERMIT,
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_owner_event_rejected",
            )

    def append_verified_claim_objection(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        owner_event_ref: ArtifactRef,
    ) -> ClaimLedgerHeadAdvanceReceipt:
        """Verify and append one claim-scoped objection through the sole head CAS."""

        if self.claim_objection_authority is None:
            return ClaimLedgerHeadResolutionNonReceipt(
                status="not_established",
                code="claim_objection_authority_unappointed",
            )
        from polisyos.scientist.evidence.claims.audit import (
            _claim_ledger_v2_inputs,
            _load_append_only_claim_ledger,
            _persist_append_only_claim_ledger,
        )
        from polisyos.scientist.evidence.claims.owner_events import (
            CLAIM_OBJECTION_EVENT_KIND,
            OWNER_EVENT_BRIDGE_KIND,
            ClaimSupersessionBridgeStatement,
            apply_claim_objection_owner_event,
            read_claim_objection_candidate,
            resolve_claim_objection_owner_event,
        )

        try:
            event = resolve_claim_objection_owner_event(
                store=self.store,
                owner_event_ref=owner_event_ref,
                authority=self.claim_objection_authority,
                expected_owner_key=owner_key,
            )
            current = self.resolve_current(owner_key=owner_key)
            if isinstance(current, ClaimLedgerHeadResolutionNonReceipt):
                return current
            for bridge_ref in current.statement.bridge_result_refs:
                if bridge_ref.kind != OWNER_EVENT_BRIDGE_KIND:
                    continue
                existing = _read_profiled_statement(
                    store=self.store,
                    record="claim_owner_event_bridge",
                    ref=bridge_ref,
                    model=ClaimSupersessionBridgeStatement,
                )
                if not isinstance(existing, ClaimSupersessionBridgeStatement):
                    raise ValueError("claim_owner_event_bridge_type_mismatch")
                if existing.owner_event_ref.kind == CLAIM_OBJECTION_EVENT_KIND:
                    existing_event = read_claim_objection_candidate(
                        store=self.store,
                        owner_event_ref=existing.owner_event_ref,
                    )
                else:
                    continue
                if (
                    existing_event.review_decision_ref == event.review_decision_ref
                    and existing_event.target_claim_id == event.target_claim_id
                ):
                    return self._head_cas().readback_existing_current(
                        owner_key=owner_key,
                        expected_bridge_result_ref=bridge_ref,
                    )
            currentness_reader = self.decision_packet_currentness_reader
            if currentness_reader is None:
                return ClaimLedgerHeadResolutionNonReceipt(
                    status="not_established",
                    code="claim_objection_decision_currentness_not_established",
                )
            if not currentness_reader.is_current_selected_packet(event.decision_packet_ref):
                return ClaimLedgerHeadResolutionNonReceipt(
                    status="rejected",
                    code="claim_objection_decision_packet_not_current",
                )
            if (
                event.prior_ledger_ref != current.statement.ledger_artifact_ref
                or event.prior_ledger_content_hash != current.statement.ledger_raw_cas_hash
            ):
                raise ValueError("claim_objection_prior_head_mismatch")
            ledger = _load_append_only_claim_ledger(
                self.store,
                current.statement.ledger_artifact_ref,
            )
            updated = apply_claim_objection_owner_event(
                store=self.store,
                ledger=ledger,
                event=event,
                owner_event_ref=owner_event_ref,
            )
            next_ledger_ref = _persist_append_only_claim_ledger(
                self.store,
                updated,
                inputs=_claim_ledger_v2_inputs(
                    base_ledger_ref=current.statement.ledger_artifact_ref,
                    source_artifact_refs=(
                        owner_event_ref,
                        event.review_packet_ref,
                        event.review_decision_ref,
                    ),
                ),
                return_selected_profile=True,
            )
            bridge_ref, _ = _persist_profiled_statement(
                store=self.store,
                record="claim_owner_event_bridge",
                value=ClaimSupersessionBridgeStatement(
                    owner_key=owner_key,
                    owner_event_ref=owner_event_ref,
                    owner_event_content_hash=str(owner_event_ref.artifact_id),
                    appointment_ref=self.claim_objection_authority.appointment_ref,
                    appointment_content_hash=str(
                        self.claim_objection_authority.appointment_ref.artifact_id
                    ),
                    decision_packet_ref=event.decision_packet_ref,
                    prior_ledger_ref=current.statement.ledger_artifact_ref,
                    prior_ledger_content_hash=current.statement.ledger_raw_cas_hash,
                    next_ledger_ref=next_ledger_ref,
                    next_ledger_content_hash=str(next_ledger_ref.artifact_id),
                ),
            )
            next_statement = ClaimLedgerHeadStatement(
                root_identity=current.statement.root_identity,
                root_receipt_ref=current.statement.root_receipt_ref,
                root_receipt_content_hash=current.statement.root_receipt_content_hash,
                owner_key=owner_key,
                ledger_artifact_ref=next_ledger_ref,
                ledger_raw_cas_hash=str(next_ledger_ref.artifact_id),
                generation=current.statement.generation + 1,
                predecessor_head_ref=current.head_ref,
                bridge_result_refs=(*current.statement.bridge_result_refs, bridge_ref),
                issuance_verifier_receipt_ref=current.statement.issuance_verifier_receipt_ref,
                issuance_verifier_receipt_content_hash=(
                    current.statement.issuance_verifier_receipt_content_hash
                ),
            )
            next_ref, next_hash = _persist_profiled_statement(
                store=self.store,
                record="claim_ledger_head",
                value=next_statement,
            )
            # Recheck the selected decision packet and the appointment at the
            # admission boundary. The earlier bridge scan intentionally handles
            # exact replays before this check, so expired grants cannot create a
            # new effect but do not make an already accepted event non-idempotent.
            if not currentness_reader.is_current_selected_packet(event.decision_packet_ref):
                return ClaimLedgerHeadResolutionNonReceipt(
                    status="rejected",
                    code="claim_objection_decision_packet_not_current",
                )
            resolve_claim_objection_owner_event(
                store=self.store,
                owner_event_ref=owner_event_ref,
                authority=self.claim_objection_authority,
                expected_owner_key=owner_key,
                admitted_at=datetime.now(UTC),
            )
            return self._head_cas().advance(
                owner_key=owner_key,
                expected_prior_head_ref=current.head_ref,
                new_head=PersistedClaimLedgerHead(
                    head_ref=next_ref,
                    head_content_hash=next_hash,
                    statement=next_statement,
                ),
                permit=_CLAIM_LEDGER_MUTATION_PERMIT,
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return ClaimLedgerHeadResolutionNonReceipt(
                status="rejected",
                code="claim_objection_rejected",
            )

    def export_current(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        audience: ClaimExportAudience,
    ) -> ClaimLedgerExport | ClaimLedgerHeadResolutionNonReceipt:
        return self._apply_current_export(
            owner_key=owner_key,
            audience=audience,
            expected_packet_ref=None,
            apply=lambda _head, export, _expiry: export,
            blocking=True,
            public_projection=audience is ClaimExportAudience.PUBLIC,
        )

    def apply_current_export[Result](
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        audience: ClaimExportAudience,
        expected_packet_ref: ArtifactRef | None = None,
        apply: Callable[[PersistedClaimLedgerHead, ClaimLedgerExport], Result],
    ) -> Result | ClaimLedgerHeadResolutionNonReceipt:
        """Apply an effect while the verified Claim, epoch and source cuts are held."""
        return self._apply_current_export(
            owner_key=owner_key,
            audience=audience,
            expected_packet_ref=expected_packet_ref,
            apply=lambda head, export, _expiry: apply(head, export),
            blocking=True,
        )

    async def apply_current_export_async[Result](
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        audience: ClaimExportAudience,
        expected_packet_ref: ArtifactRef | None = None,
        timeout_seconds: float,
        apply: Callable[
            [PersistedClaimLedgerHead, ClaimLedgerExport, ClaimDeliveryLease], Awaitable[Result]
        ],
    ) -> Result | ClaimLedgerHeadResolutionNonReceipt:
        """Await delivery under the owner fences, with a cooperative deadline.

        Locks and journal transactions stay on one worker until the async
        callback finishes or acknowledges cancellation. It must await the
        lease's checkpoint before each send and must not re-enter the Claim or
        source-rights owner. A partial send cannot be recalled; the caller must
        report that outcome separately.
        """
        import anyio

        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("claim_export_timeout_invalid")
        deadline = time.monotonic() + timeout_seconds

        async def deliver(
            head: PersistedClaimLedgerHead,
            export: ClaimLedgerExport,
            source_expiry: datetime | None,
        ) -> Result:
            # A caller may have cancelled while the worker was preparing the
            # snapshot. Reach a cancellation point before any delivery effect.
            await anyio.lowlevel.checkpoint()

            lease = ClaimDeliveryLease(deadline=deadline, source_expiry=source_expiry)
            try:
                with bind_owner_delivery():
                    with anyio.fail_after(await lease.checkpoint()):
                        result = await apply(head, export, lease)
                        await lease.checkpoint()
                        return result
            finally:
                lease._close()

        def worker() -> Result | ClaimLedgerHeadResolutionNonReceipt:
            def call_on_event_loop(
                head: PersistedClaimLedgerHead,
                export: ClaimLedgerExport,
                expiry: datetime | None,
            ) -> Result:
                anyio.from_thread.check_cancelled()
                try:
                    return anyio.from_thread.run(deliver, head, export, expiry)
                except FutureCancelledError:
                    # Preserve the caller's native cancellation rather than
                    # leaking a cross-thread Future exception to the ASGI task.
                    anyio.from_thread.check_cancelled()
                    raise

            return self._apply_current_export(
                owner_key=owner_key,
                audience=audience,
                expected_packet_ref=expected_packet_ref,
                apply=call_on_event_loop,
                blocking=False,
            )

        return await anyio.to_thread.run_sync(worker, abandon_on_cancel=False)

    def _apply_current_export[Result](
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        audience: ClaimExportAudience,
        expected_packet_ref: ArtifactRef | None,
        apply: Callable[[PersistedClaimLedgerHead, ClaimLedgerExport, datetime | None], Result],
        blocking: bool,
        public_projection: bool = False,
    ) -> Result | ClaimLedgerHeadResolutionNonReceipt:
        from polisyos.scientist.evidence.claims.audit import _load_append_only_claim_ledger
        from polisyos.scientist.evidence.claims.export import _format_resolved_claim_ledger

        def format_locked(current: PersistedClaimLedgerHead) -> Result:
            if expected_packet_ref is not None:
                root = _read_profiled_statement(
                    store=self.store,
                    record="claim_ledger_root",
                    ref=current.statement.root_receipt_ref,
                    model=ClaimLedgerRootStatement,
                )
                if not isinstance(root, ClaimLedgerRootStatement):
                    raise ValueError("claim_packet_binding_not_established")
                basis = _read_profiled_statement(
                    store=self.store,
                    record="claim_ledger_root_basis",
                    ref=root.basis_ref,
                    model=ClaimLedgerRootBasisStatement,
                )
                if (
                    not isinstance(basis, ClaimLedgerRootBasisStatement)
                    or basis.owner_key != owner_key
                    or basis.decision_packet_ref != expected_packet_ref
                ):
                    raise ValueError("claim_packet_binding_not_established")
            ledger = _load_append_only_claim_ledger(
                self.store,
                current.statement.ledger_artifact_ref,
            )
            observed_batches = _snapshot_completed_epoch_batches(
                self.completed_batches, store=self.store
            )
            pending_projection = _resolve_claim_pending_projection(
                store=self.store,
                current=current,
                observed_batches=observed_batches,
                scratch_directory=self.inventory_scratch_directory,
                scratch_max_bytes=self.inventory_scratch_max_bytes,
                resource_profile=self.inventory_resource_profile,
                checkpoint_policy=self.pending_checkpoint_policy,
            )
            with (
                _hold_reconciled_epoch_snapshot(
                    owner=self.completed_batches, observed=observed_batches, store=self.store
                ),
                _hold_current_claim_source_rights(
                    store=self.store,
                    ledger=ledger,
                    rights=self.source_rights,
                    audience=audience,
                    public_projection=public_projection,
                ) as cut,
            ):
                export = _format_resolved_claim_ledger(
                    ledger,
                    unresolved_sources=_unresolved_claim_sources(
                        self.store, ledger, withheld=cut.withheld
                    ),
                    withheld_source_claims=cut.withheld,
                    audience=audience,
                    pending_projection=pending_projection,
                )
                with bind_owner_delivery():
                    try:
                        return apply(current, export, cut.expires_at)
                    except Exception as error:
                        raise _ClaimExportConsumerError(error) from error

        try:
            return self._head_cas().export_locked(
                owner_key=owner_key, formatter=format_locked, blocking=blocking
            )
        except _ClaimExportConsumerError as error:
            raise error.error from error

    def migrate_legacy_roots(
        self,
    ) -> tuple[ClaimLedgerHeadAdvanceReceipt | ClaimLedgerHeadResolutionNonReceipt, ...]:
        if (
            self.issuance_verifier is None
            or not callable(getattr(self.issuance_verifier, "verify_and_persist_exact", None))
            or self.head_index_root is None
            or self.decision_packets is None
            or self.independent_walk is None
        ):
            return (
                ClaimLedgerHeadResolutionNonReceipt(
                    status="not_established",
                    code="claim_head_issuance_unverified",
                ),
            )
        try:
            inventory = RepositoryClaimLedgerRootInventory(
                store=self.store,
                decision_packets=self.decision_packets,
                independent_walk=self.independent_walk,
                issuance_evidence=self.issuance_evidence,
                inventory_scratch_directory=self.inventory_scratch_directory,
                inventory_scratch_max_bytes=self.inventory_scratch_max_bytes,
                inventory_resource_profile=self.inventory_resource_profile,
            )
            denominator, _, _ = inventory.resolve_complete_roots()
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return (
                ClaimLedgerHeadResolutionNonReceipt(
                    status="rejected",
                    code="claim_head_content_mismatch",
                ),
            )

        outcomes: list[ClaimLedgerHeadAdvanceReceipt] = []
        for assessment in denominator.assessments:
            if (
                assessment.disposition != "migration_required"
                or assessment.root_identity is None
                or assessment.root_receipt_ref is None
                or assessment.root_receipt_content_hash is None
                or assessment.root_issuance_evidence_ref is None
                or assessment.owner_key is None
            ):
                outcomes.append(
                    ClaimLedgerHeadResolutionNonReceipt(
                        status="not_established",
                        code="claim_head_issuance_unverified",
                    )
                )
                continue
            verified = self.issuance_verifier.verify_and_persist_exact(
                root_receipt_ref=assessment.root_receipt_ref,
                expected_owner_key=assessment.owner_key,
            )
            if isinstance(verified, ClaimLedgerIssuanceNonReceipt):
                outcomes.append(
                    ClaimLedgerHeadResolutionNonReceipt(
                        status=verified.status,
                        code="claim_head_issuance_unverified",
                    )
                )
                continue
            if (
                verified.root.root_receipt_ref != assessment.root_receipt_ref
                or verified.root.root_receipt_content_hash != assessment.root_receipt_content_hash
                or verified.root.statement.root_identity != assessment.root_identity
                or verified.root.statement.issuance_evidence_ref
                != assessment.root_issuance_evidence_ref
                or verified.predicate_class != "independently_reconciled"
            ):
                outcomes.append(
                    ClaimLedgerHeadResolutionNonReceipt(
                        status="rejected",
                        code="claim_head_issuance_unverified",
                    )
                )
                continue
            statement = ClaimLedgerHeadStatement(
                root_identity=assessment.root_identity,
                root_receipt_ref=assessment.root_receipt_ref,
                root_receipt_content_hash=assessment.root_receipt_content_hash,
                owner_key=assessment.owner_key,
                ledger_artifact_ref=assessment.ledger_artifact_ref,
                ledger_raw_cas_hash=assessment.ledger_raw_cas_hash,
                generation=0,
                predecessor_head_ref=None,
                bridge_result_refs=(),
                issuance_verifier_receipt_ref=verified.verifier_receipt_ref,
                issuance_verifier_receipt_content_hash=(verified.verifier_receipt_content_hash),
            )
            head_ref, head_hash = _persist_profiled_statement(
                store=self.store,
                record="claim_ledger_head",
                value=statement,
            )
            outcomes.append(
                self._head_cas().advance(
                    owner_key=assessment.owner_key,
                    expected_prior_head_ref=None,
                    new_head=PersistedClaimLedgerHead(
                        head_ref=head_ref,
                        head_content_hash=head_hash,
                        statement=statement,
                    ),
                    permit=_CLAIM_LEDGER_MUTATION_PERMIT,
                )
            )
        return tuple(outcomes)


def persist_initial_candidate_claim_ledger(
    store: artifacts.FileSystemCAS,
    ledger: ClaimLedger,
    *,
    producer: artifacts.ProducerInfo,
    reason: str,
) -> ArtifactRef:
    """Record a new append-only candidate ledger without appointing a claim head."""
    from polisyos.scientist.evidence.claims.audit import _persist_append_only_claim_ledger
    from polisyos.scientist.evidence.claims.lifecycle import build_initial_append_only_ledger
    from polisyos.scientist.evidence.claims.models import ClaimPublishability

    if not ledger.claims or any(
        claim.publishability
        not in (ClaimPublishability.INTERNAL_ONLY, ClaimPublishability.REVIEW_REQUIRED)
        for claim in ledger.claims
    ):
        raise ValueError("candidate_claim_ledger_requires_non_releasing_claims")
    candidate = build_initial_append_only_ledger(ledger, actor_id=producer.component, reason=reason)
    return _persist_append_only_claim_ledger(
        store,
        candidate,
        inputs=[
            artifacts.input_ref_from_artifact_ref(ref, role=f"claim_lifecycle_source[{index}]")
            for index, ref in enumerate(ledger.source_artifact_refs)
        ],
        producer=producer,
        return_selected_profile=True,
    )


def build_default_claim_ledger_owner(*, store: ArtifactStore) -> ClaimLedgerOwnerPort:
    """Build the one production Claim owner composition: explicitly unappointed."""

    return UnappointedClaimLedgerOwner(store=store)


RepositoryClaimLedgerOwner = _RepositoryClaimLedgerOwner


__all__ = [
    "CLAIM_LEDGER_AUTHORITY_PURPOSE",
    "GuardedClaimInventoryScanRequest",
    "RepositoryClaimLedgerOwner",
    "ClaimDeliveryLease",
    "ClaimBridgePendingStatement",
    "ClaimDependencyDenominatorReceipt",
    "ClaimDependencyDenominatorRow",
    "ClaimLedgerHeadAdvanceConflict",
    "ClaimLedgerHeadAdvanceReceipt",
    "ClaimLedgerHeadAdvanced",
    "ClaimLedgerCurrentHeadProjection",
    "ClaimLedgerExportService",
    "ClaimLedgerCandidateProjection",
    "ClaimLedgerHeadReadbackStatement",
    "ClaimLedgerHeadResolutionNonReceipt",
    "ClaimLedgerHeadStatement",
    "ClaimLedgerIssuanceNonReceipt",
    "ClaimLedgerLifecycleLimitation",
    "ClaimLedgerOwnerKey",
    "ClaimLedgerOwnerKeyDerivationInput",
    "ClaimLedgerOwnerPort",
    "ClaimLedgerPreparationStatement",
    "ClaimLedgerRootAssessment",
    "ClaimLedgerRootBasisStatement",
    "ClaimLedgerRootDenominatorReceipt",
    "ClaimLedgerRootStatement",
    "ClaimLedgerRootVerificationReceipt",
    "ClaimLifecycleBridgeAdvanced",
    "ClaimLifecycleBridgeAuthorityResult",
    "ClaimLifecycleBridgeNonReceipt",
    "ClaimLifecycleBridgeResultStatement",
    "DecisionPacketRootRow",
    "DecisionPacketRootSnapshot",
    "DecisionPacketRootSnapshotStatement",
    "PacketBoundClaimLedgerSnapshot",
    "PersistedClaimBridgePending",
    "PersistedClaimLedgerHead",
    "PersistedClaimLedgerRoot",
    "PersistedClaimLifecycleBridgeResult",
    "PreparedClaimLedgerInitialization",
    "UnappointedClaimLedgerOwner",
    "VerifiedClaimLedgerIssuance",
    "derive_claim_ledger_owner_scope_ref",
    "persist_initial_candidate_claim_ledger",
    "project_claim_ledger_current_head",
]
