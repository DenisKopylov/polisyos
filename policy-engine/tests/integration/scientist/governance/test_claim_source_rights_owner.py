"""Exercise source-holder rights at the real Claim owner export boundary."""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.artifacts import ArtifactWriteOptions, FileSystemCAS, load_core_json_artifact
from polisyos.core.security import AccessScope, PIIAccessLevel, PolicyOSRole
from polisyos.core.security.tenant_context import (
    reset_current_access_scope,
    set_current_access_scope,
)
from polisyos.fabric.docs.library import (
    DocumentSpan,
    DocumentTransport,
    document_representation_sha256,
    persist_http_document,
)
from polisyos.fabric.docs.types import DocSourceSpec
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
    PacketBoundClaimLedgerSnapshot,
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
    persist_source_claim_candidate,
)
from polisyos.scientist.methods.search.readiness import DecisionReadiness
from tests.unit.scientist.evidence.claims.test_head_index import (
    _fixture_policy,
    _FixtureIssuanceVerifier,
    _FixturePolicyResolver,
    _FixtureRootIssuer,
    _initialize_owner_from_ledger,
    _static_completed_batches,
)


def test_current_owner_rechecks_exact_grant_before_every_export(
    tmp_path: Path, monkeypatch
) -> None:
    """A real signed grant is held through export and revocation closes readback."""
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
    text = "An independent count contains 38 of 200 households."
    data = f"<article><p>{text}</p></article>".encode()
    url = "https://evidence.example.test/count"
    document = persist_http_document(
        cas=store,
        fact_log_root=tmp_path / "facts",
        source=DocSourceSpec(
            canonical_url=url,
            retrieved_at=now,
            license="test grant",
            source_type="official_statistics",
            publisher=holder.issuer_id,
        ),
        mime="text/html",
        raw_bytes=data,
        transport=DocumentTransport(
            requested_url=url,
            final_url=url,
            redirect_chain=(),
            status_code=200,
            content_type="text/html",
            retrieved_at=now,
            byte_size=len(data),
            max_bytes=10_000,
        ),
        attempt="grant-owner-test",
    )
    window = SourceDateWindow(start=date(2025, 1, 1), end=date(2025, 12, 31))
    request = SourceUseRequest(
        grant_id="grant-1",
        source_id=document.representation.doc_source_id,
        source_sha256=document_representation_sha256(document.representation_ref),
        purpose="policy-analysis",
        audience="public",
        window=window,
    )
    grant = SourceUseGrant(
        **request.model_dump(mode="python"),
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
            grant=grant, signature=holder_key.sign(grant.signature_payload()).hex()
        )
    )
    normalized = load_core_json_artifact(store, document.representation.normalized_ref)["text"]
    start = normalized.index(text)
    candidate = SourceClaimCandidate(
        claim_id="source-claim",
        run_id="grant-owner-run",
        revision=1,
        candidate_submitter_id=scope.user_sub,
        assertion=FactualMeasure(
            measure="households",
            population="households",
            observation_window=window,
            numerator=38,
            denominator=200,
            unit="households",
            direction="level",
            applicability="local census",
        ),
        representation_ref=document.representation_ref,
        source_request=request,
        span=DocumentSpan(
            quote=text,
            locator=FragmentLocator(
                anchor_kind=AnchorKind.PARAGRAPH,
                offset_start=start,
                offset_end=start + len(text),
            ),
        ),
    )
    candidate_ref = persist_source_claim_candidate(store, candidate, rights=rights, scope=scope)
    second_request = request.model_copy(update={"grant_id": "grant-2"})
    second_grant = grant.model_copy(update={"grant_id": "grant-2"})
    second_grant_hash = rights.issue(
        SignedSourceUseGrant(
            grant=second_grant,
            signature=holder_key.sign(second_grant.signature_payload()).hex(),
        )
    )
    unrelated_grant = grant.model_copy(update={"grant_id": "grant-unrelated"})
    unrelated_grant_hash = rights.issue(
        SignedSourceUseGrant(
            grant=unrelated_grant,
            signature=holder_key.sign(unrelated_grant.signature_payload()).hex(),
        )
    )
    second_candidate = candidate.model_copy(
        update={"claim_id": "secondary-source", "source_request": second_request}
    )
    second_candidate_ref = persist_source_claim_candidate(
        store, second_candidate, rights=rights, scope=scope
    )
    independent = store.put_bytes(
        b"separately retained evidence",
        ArtifactWriteOptions(kind="fixture.independent", media_type="text/plain"),
    )
    source_claim = ClaimRecord(
        claim_id="source-claim",
        run_id="grant-owner-run",
        claim_type=ClaimType.FACTUAL,
        text=text,
        support_status=ClaimSupportStatus.SUPPORTED,
        publishability=ClaimPublishability.PUBLISHABLE,
        readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
        evidence_refs=[document.representation_ref],
        provenance_ref=candidate_ref,
        metadata={"source_rights_event_sha256": grant_hash},
    )
    other_claim = ClaimRecord(
        claim_id="independent",
        run_id="grant-owner-run",
        claim_type=ClaimType.FACTUAL,
        text="An independent fact remains retained.",
        support_status=ClaimSupportStatus.SUPPORTED,
        publishability=ClaimPublishability.PUBLISHABLE,
        readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
        evidence_refs=[independent],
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
    prepared, packet_ref, initial = _initialize_owner_from_ledger(
        owner=owner,
        store=store,
        ledger=ClaimLedger(
            run_id="grant-owner-run",
            claims=[source_claim, other_claim],
            source_artifact_refs=[candidate_ref, second_candidate_ref],
        ),
    )
    token = set_current_access_scope(scope)
    try:
        no_journal = replace(owner, source_rights=None).export_current(
            owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
        )
        assert isinstance(no_journal, ClaimLedgerHeadResolutionNonReceipt)
        assert no_journal.code == "claim_source_rights_unavailable"
        no_scope_token = set_current_access_scope(None)
        try:
            no_scope = owner.export_current(
                owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
            )
        finally:
            reset_current_access_scope(no_scope_token)
        assert isinstance(no_scope, ClaimLedgerHeadResolutionNonReceipt)
        assert no_scope.code == "claim_source_rights_unavailable"
        wrong_scope_token = set_current_access_scope(replace(scope, user_sub="other"))
        try:
            wrong_scope = owner.export_current(
                owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
            )
        finally:
            reset_current_access_scope(wrong_scope_token)
        assert isinstance(wrong_scope, ClaimLedgerHeadResolutionNonReceipt)
        assert wrong_scope.code == "claim_source_rights_unavailable"
        wrong_audience = owner.export_current(
            owner_key=prepared.owner_key, audience=ClaimExportAudience.EXPERT
        )
        assert isinstance(wrong_audience, ClaimLedgerHeadResolutionNonReceipt)
        assert wrong_audience.code == "claim_source_rights_unavailable"
        snapshot = owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
        assert isinstance(snapshot, PacketBoundClaimLedgerSnapshot)
        assert snapshot.head == initial.new_head

        import polisyos.fabric.ingestion.source_rights as source_rights_module
        import polisyos.scientist.evidence.claims.export as export_module
        import polisyos.scientist.evidence.claims.head_index as head_index_module

        unrelated_revocation = SourceUseRevocation(
            grant_id=unrelated_grant.grant_id,
            grant_event_sha256=unrelated_grant_hash,
            holder=holder,
            rights_revision=2,
            reason="unrelated_source_withdrawn",
            issued_at=datetime.now(UTC),
        )
        unrelated_signed = SignedSourceUseRevocation(
            revocation=unrelated_revocation,
            signature=holder_key.sign(unrelated_revocation.signature_payload()).hex(),
        )
        unrelated_finished = threading.Event()
        unrelated_errors: list[BaseException] = []

        def revoke_unrelated() -> None:
            try:
                rights.revoke(unrelated_signed)
            except BaseException as error:
                unrelated_errors.append(error)
            finally:
                unrelated_finished.set()

        unrelated_thread = threading.Thread(target=revoke_unrelated)
        original_pending = head_index_module._resolve_claim_pending_projection

        def finish_withdrawal_during_inventory(*args, **kwargs):
            unrelated_thread.start()
            assert unrelated_finished.wait(2)
            return original_pending(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(
                head_index_module,
                "_resolve_claim_pending_projection",
                finish_withdrawal_during_inventory,
            )
            while_preparing = owner.export_current(
                owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
            )
        unrelated_thread.join(timeout=5)
        assert not unrelated_thread.is_alive() and not unrelated_errors
        assert isinstance(while_preparing, ClaimLedgerExport)

        original_formatter = export_module._format_resolved_claim_ledger

        class ControlledDatetime(datetime):
            current = datetime.now(UTC)

            @classmethod
            def now(cls, tz=None):
                return cls.current

        def expire_while_formatting(*args, **kwargs):
            result = original_formatter(*args, **kwargs)
            ControlledDatetime.current = grant.expires_at + timedelta(seconds=1)
            return result

        with monkeypatch.context() as patch:
            patch.setattr(source_rights_module, "datetime", ControlledDatetime)
            patch.setattr(export_module, "_format_resolved_claim_ledger", expire_while_formatting)
            expired = owner.export_current(
                owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
            )
        assert isinstance(expired, ClaimLedgerHeadResolutionNonReceipt)
        assert expired.code == "claim_source_rights_unavailable"

        revocation = SourceUseRevocation(
            grant_id=second_grant.grant_id,
            grant_event_sha256=second_grant_hash,
            holder=holder,
            rights_revision=2,
            reason="source_holder_withdrew_permission",
            issued_at=datetime.now(UTC),
        )
        signed_revocation = SignedSourceUseRevocation(
            revocation=revocation,
            signature=holder_key.sign(revocation.signature_payload()).hex(),
        )
        started, finished = threading.Event(), threading.Event()
        errors: list[BaseException] = []

        def revoke_in_parallel() -> None:
            started.set()
            try:
                rights.revoke(signed_revocation)
            except BaseException as error:
                errors.append(error)
            finally:
                finished.set()

        thread = threading.Thread(target=revoke_in_parallel)

        def format_while_revocation_waits(*args, **kwargs):
            thread.start()
            assert started.wait(2)
            assert not finished.wait(0.1)
            return original_formatter(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(
                export_module, "_format_resolved_claim_ledger", format_while_revocation_waits
            )
            admitted = owner.export_current(
                owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
            )
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert not errors
        assert finished.is_set()
        assert rights.current_head(grant.grant_id).status == "current"
        assert rights.current_head(second_grant.grant_id).status == "revoked"
        assert isinstance(admitted, ClaimLedgerExport)
        assert {row.claim_id: row.visible for row in admitted.claims} == {
            "source-claim": True,
            "independent": True,
        }
        denied = owner.export_current(
            owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC
        )
        assert isinstance(denied, ClaimLedgerHeadResolutionNonReceipt)
        assert denied.code == "claim_source_rights_unavailable"
        blocked_snapshot = owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
        assert isinstance(blocked_snapshot, ClaimLedgerHeadResolutionNonReceipt)
        assert blocked_snapshot.code == "claim_source_rights_unavailable"
        historical = owner.verify_historical_packet_snapshot(snapshot=snapshot)
        assert isinstance(historical, ClaimLedgerHeadResolutionNonReceipt)
        assert historical.code == "claim_source_rights_unavailable"
        assert owner.resolve_current(owner_key=prepared.owner_key) == initial.new_head
    finally:
        reset_current_access_scope(token)
