"""Keep source-rights invalidation scoped to the claims that depend on it."""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.artifacts import (
    ArtifactWriteOptions,
    FileSystemCAS,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.security import AccessScope, PIIAccessLevel, PolicyOSRole
from polisyos.core.security.tenant_context import (
    reset_current_access_scope,
    set_current_access_scope,
)
from polisyos.fabric.docs.library import DocumentSpan
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SignedSourceUseRevocation,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRequest,
    SourceUseRevocation,
)
from polisyos.ir.loading.citations import AnchorKind, FragmentLocator
from polisyos.scientist.evidence.claims.export import ClaimExportAudience, ClaimLedgerExport
from polisyos.scientist.evidence.claims.head_index import (
    ArtifactStoreDecisionPacketRootRepository,
    ClaimLedgerHeadResolutionNonReceipt,
    FilesystemArtifactStoreClaimRootWalk,
    _RepositoryClaimLedgerOwner,
)
from polisyos.scientist.evidence.claims.models import (
    ClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSupportStatus,
    ClaimType,
)
from polisyos.scientist.evidence.claims.source_semantics import (
    FactualMeasure,
    SourceClaimCandidate,
)
from polisyos.scientist.evidence.decision_readiness import DecisionReadiness
from tests.unit.scientist.evidence.claims.test_head_index import (
    _fixture_policy,
    _FixtureIssuanceVerifier,
    _FixturePolicyResolver,
    _FixtureRootIssuer,
    _initialize_owner_from_ledger,
    _static_completed_batches,
)


def test_shared_source_revocation_limits_only_dependent_claim_paths(tmp_path: Path) -> None:
    """A shared source feeds two claims; a separate claim remains readable."""
    now = datetime.now(UTC)
    store = FileSystemCAS(tmp_path / "cas")
    holder = SourceHolder(issuer_id="holder", tenant_id="publisher", cell_id="source")
    scope = AccessScope(
        tenant_id="tenant",
        cell_id="cell",
        principal_type="user",
        user_sub="author",
        roles=frozenset({PolicyOSRole.ANALYST}),
        max_pii_tier=PIIAccessLevel.HIGH,
        mfa_verified=True,
    )
    holder_key = Ed25519PrivateKey.generate()
    rights = SourceRightsJournal(
        tmp_path / "rights.sqlite3",
        holder_keys={holder: holder_key.public_key().public_bytes_raw()},
    )
    shared_source_bytes = b"one signed source used by two claim paths"
    shared_source_ref = store.put_bytes(
        shared_source_bytes,
        ArtifactWriteOptions(kind="fixture.shared-source", media_type="text/plain"),
    )
    source_request = SourceUseRequest(
        grant_id="shared-fact-grant",
        source_id="shared-fact",
        source_sha256="sha256:" + hashlib.sha256(shared_source_bytes).hexdigest(),
        purpose="policy-analysis",
        audience="public",
        window=SourceDateWindow(start=date(2025, 1, 1), end=date(2025, 12, 31)),
    )
    grant = SourceUseGrant(
        **source_request.model_dump(mode="python"),
        holder=holder,
        recipient=SourceRecipient(tenant_id="tenant", cell_id="cell", subject="author"),
        effects=("read", "store", "derive", "release"),
        rights_revision=1,
        legal_profile="fixture",
        storage_profile="fixture",
        issued_at=now - timedelta(minutes=2),
        effective_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(hours=1),
    )
    grant_hash = rights.issue(
        SignedSourceUseGrant(
            grant=grant,
            signature=holder_key.sign(grant.signature_payload()).hex(),
        )
    )
    assertion = FactualMeasure(
        measure="households",
        population="households",
        observation_window=source_request.window,
        numerator=38,
        denominator=200,
        unit="households",
        direction="level",
        applicability="local census",
    )

    def persist_candidate(claim_id: str, request: SourceUseRequest = source_request):
        quote = f"Shared source supports {claim_id}."
        candidate = SourceClaimCandidate(
            claim_id=claim_id,
            run_id="dependency-diamond",
            revision=1,
            candidate_submitter_id=scope.user_sub,
            assertion=assertion,
            representation_ref=shared_source_ref,
            source_request=request,
            span=DocumentSpan(
                quote=quote,
                locator=FragmentLocator(
                    anchor_kind=AnchorKind.PARAGRAPH,
                    offset_start=0,
                    offset_end=len(quote),
                ),
            ),
        )
        candidate_ref = store.put_json(
            candidate,
            ArtifactWriteOptions(
                kind="scientist.source_claim_candidate",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.scientist.source_claim_candidate", version="1"),
                inputs=[
                    input_ref_from_artifact_ref(shared_source_ref, role="source_representation")
                ],
            ),
            return_selected_profile=True,
        )
        rights.bind_artifacts(scope, request, (candidate_ref,))
        return candidate_ref

    candidate_a = persist_candidate("dependent-a")
    candidate_b = persist_candidate("dependent-b")
    alternate = grant.model_copy(update={"grant_id": "separate-release-grant"})
    alternate_hash = rights.issue(
        SignedSourceUseGrant(
            grant=alternate,
            signature=holder_key.sign(alternate.signature_payload()).hex(),
        )
    )
    same_bytes = persist_candidate(
        "independently-authorized",
        source_request.model_copy(update={"grant_id": alternate.grant_id}),
    )
    independent_ref = store.put_bytes(
        b"independent source remains available",
        ArtifactWriteOptions(kind="fixture.independent", media_type="text/plain"),
    )

    def source_claim(claim_id: str, candidate_ref, event_digest: str = grant_hash):
        return ClaimRecord(
            claim_id=claim_id,
            run_id="dependency-diamond",
            claim_type=ClaimType.FACTUAL,
            text=f"Claim {claim_id} depends on the shared source.",
            support_status=ClaimSupportStatus.SUPPORTED,
            publishability=ClaimPublishability.PUBLISHABLE,
            readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
            evidence_refs=[shared_source_ref],
            provenance_ref=candidate_ref,
            metadata={"source_rights_event_sha256": event_digest},
        )

    independent_claim = ClaimRecord(
        claim_id="independent",
        run_id="dependency-diamond",
        claim_type=ClaimType.FACTUAL,
        text="The independent branch does not depend on the withdrawn source.",
        support_status=ClaimSupportStatus.SUPPORTED,
        publishability=ClaimPublishability.PUBLISHABLE,
        readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
        evidence_refs=[independent_ref],
    )
    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_FixtureRootIssuer(store),
        issuance_verifier=_FixtureIssuanceVerifier(store),
        head_index_root=tmp_path / "heads",
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=store, verifier_provenance_ref=policy.verifier_provenance_ref
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store, artifact_root=store.root
        ),
        completed_batches=_static_completed_batches(store, ()),
        source_rights=rights,
    )
    prepared, _packet_ref, _initial = _initialize_owner_from_ledger(
        owner=owner,
        store=store,
        ledger=ClaimLedger(
            run_id="dependency-diamond",
            claims=[
                source_claim("dependent-a", candidate_a),
                source_claim("dependent-b", candidate_b),
                independent_claim,
                source_claim("independently-authorized", same_bytes, alternate_hash),
            ],
            source_artifact_refs=[
                candidate_a,
                candidate_b,
                shared_source_ref,
                independent_ref,
                same_bytes,
            ],
        ),
    )
    access_token = set_current_access_scope(scope)
    try:
        before = owner.export_current(
            owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
        )
        assert isinstance(before, ClaimLedgerExport)
        assert {claim.claim_id: claim.visible for claim in before.claims} == {
            "dependent-a": True,
            "dependent-b": True,
            "independent": True,
            "independently-authorized": True,
        }

        revocation = SourceUseRevocation(
            grant_id=grant.grant_id,
            grant_event_sha256=grant_hash,
            holder=holder,
            rights_revision=2,
            reason="shared_source_withdrawn",
            issued_at=datetime.now(UTC),
        )
        rights.revoke(
            SignedSourceUseRevocation(
                revocation=revocation,
                signature=holder_key.sign(revocation.signature_payload()).hex(),
            )
        )

        after = owner.export_current(
            owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
        )
        assert isinstance(after, ClaimLedgerExport), (
            "The owner refused the whole export after one shared-source revocation; "
            "it must retain a scoped projection that hides both dependent paths and "
            "keeps the independent claim visible. "
            f"Observed: {after!r}"
        )
        assert {claim.claim_id: claim.visible for claim in after.claims} == {
            "dependent-a": False,
            "dependent-b": False,
            "independent": True,
            "independently-authorized": True,
        }
        assert after.metadata["claim_currentness"] == "not_established"
        assert sorted(after.omitted_claim_ids) == ["dependent-a", "dependent-b"]
        for claim in after.claims:
            if not claim.visible:
                assert claim.omission_reason == "claim_source_rights_unavailable"
                assert claim.publishability == ClaimPublishability.REVIEW_REQUIRED.value
                assert not claim.text and not claim.evidence_refs
                assert not claim.evidence_ref_count
                assert not claim.counterevidence_ref_count
                assert not claim.reviewer_ref_count
        assert "Claim dependent-a depends" not in after.model_dump_json()
        assert "Claim dependent-b depends" not in after.model_dump_json()
        assert "Claim independently-authorized depends" in after.model_dump_json()
        leak = after.model_dump(mode="json")
        hidden = next(row for row in leak["claims"] if not row["visible"])
        hidden["evidence_ref_count"] = 1
        with pytest.raises(ValueError, match="withdrawn_claim_leaks_content"):
            ClaimLedgerExport.model_validate(leak)
        assert "The independent branch" in after.model_dump_json()

        # The read-only projection cannot be used to perform a protected effect.
        effects: list[ClaimLedgerExport] = []
        refusal = owner.apply_current_export(
            owner_key=prepared.owner_key,
            audience=ClaimExportAudience.PUBLIC,
            apply=lambda _head, report: effects.append(report),
        )
        assert isinstance(refusal, ClaimLedgerHeadResolutionNonReceipt)
        assert refusal.code == "claim_source_rights_unavailable"
        assert not effects
    finally:
        reset_current_access_scope(access_token)


def test_withdrawal_follows_only_resolved_lifecycle_edges(tmp_path: Path) -> None:
    """A missing parent or a contradictory selected successor closes the projection."""
    from polisyos.scientist.evidence.claims.head_index import _withdrawn_claim_paths
    from polisyos.scientist.evidence.claims.lifecycle import (
        AppendOnlyClaimLedger,
        ClaimLifecycleAction,
        ClaimLifecycleEvent,
    )
    from polisyos.scientist.evidence.claims.owner_events import (
        persist_claim_supersession_successor,
    )

    store = FileSystemCAS(tmp_path / "cas")
    source = store.put_bytes(
        b"withdrawn input", ArtifactWriteOptions(kind="fixture.source", media_type="text/plain")
    )
    unaffected = store.put_bytes(
        b"separate evidence", ArtifactWriteOptions(kind="fixture.source", media_type="text/plain")
    )
    rows = [
        ClaimRecord(
            claim_id=name,
            run_id="split-merge",
            claim_type=ClaimType.FACTUAL,
            text=f"summary {name}",
            support_status=ClaimSupportStatus.SUPPORTED,
            publishability=ClaimPublishability.PUBLISHABLE,
            readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
            evidence_refs=[source] if name == "input" else [unaffected],
        )
        for name in ("input", "combined", "downstream", "independent")
    ]
    merge = ClaimLifecycleEvent(
        event_id="merge",
        run_id="split-merge",
        claim_id="input",
        action=ClaimLifecycleAction.MERGED,
        actor_id="owner",
        reason="merged result",
        metadata={"source_claim_ids": ["input", "independent"], "target_claim_ids": ["combined"]},
    )
    successor_ref = persist_claim_supersession_successor(store=store, claim=rows[2])
    replacement = ClaimLifecycleEvent(
        event_id="replace",
        run_id="split-merge",
        claim_id="combined",
        action=ClaimLifecycleAction.SUPERSEDED,
        actor_id="owner",
        reason="new summary",
        next_claim_ref=successor_ref,
    )

    def project(*events: ClaimLifecycleEvent) -> frozenset[str]:
        ledger = AppendOnlyClaimLedger(
            run_id="split-merge", current_claims=rows, events=list(events)
        )
        return _withdrawn_claim_paths(ledger, tuple(rows), {str(source.artifact_id)}, set(), store)

    assert project(merge, replacement) == {"input", "combined", "downstream"}
    with pytest.raises(ValueError, match="claim_source_rights_unavailable"):
        project(
            merge.model_copy(
                update={
                    "metadata": {
                        "source_claim_ids": ["independent"],
                        "target_claim_ids": ["combined"],
                    }
                }
            )
        )
    with pytest.raises(ValueError, match="claim_source_rights_unavailable"):
        project(
            merge,
            replacement.model_copy(update={"metadata": {"superseded_by_claim_id": "independent"}}),
        )
