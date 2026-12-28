"""Produce real selected Fabric/Lex artifacts for a bounded fictional legal corpus."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from html import escape
from typing import TYPE_CHECKING

from polisyos.core.artifacts import (
    Ed25519Signer,
    FileSystemCAS,
    KeyPair,
    load_core_json_artifact,
)
from polisyos.data_forge.read_api.legal import (
    LegalCitationTarget,
    LegalSourceHolderKey,
    LegalSourcePublisher,
    LegalSourceRelationAttestation,
    LegalSourceRelationRequest,
    LegalSourceScope,
    LegalSourceTrust,
    persist_legal_source_attestation,
    persist_legal_source_relation,
)
from polisyos.fabric.docs import (
    DocSourceSpec,
    DocumentRole,
    DocumentSpan,
    DocumentTransport,
    begin_document_capture,
    document_representation_sha256,
    persist_http_document,
)
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRequest,
)
from polisyos.ir.loading import AnchorKind, FragmentLocator
from polisyos.lex.normpack.corpus_review import (
    LegalCorpusAction,
    LegalCorpusDependency,
    LegalCorpusProfile,
    LegalCorpusRequirement,
    LegalCorpusReviewRequest,
    LegalCorpusTrust,
    LegalCorpusVersion,
    execute_legal_corpus_review,
    persist_legal_corpus_profile,
)

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Literal

    from polisyos.core.artifacts import ArtifactRef
    from polisyos.data_forge.read_api.legal import LegalSourceLevel


def instant(day: date) -> datetime:
    """Set a fixture's disclosed knowledge time at UTC midnight."""
    return datetime.combine(day, time.min, tzinfo=UTC)


@dataclass(slots=True)
class LegalCorpusSourceFixture:
    """Materialize each local fixture version through the ordinary document owner."""

    store: FileSystemCAS
    path: Path
    scope: LegalSourceScope
    holder: SourceHolder
    recipient: SourceRecipient
    holder_key: KeyPair = field(default_factory=KeyPair.generate)
    source_key: KeyPair = field(default_factory=KeyPair.generate)
    inventory_key: KeyPair = field(default_factory=KeyPair.generate)
    publishers: dict[str, LegalSourcePublisher] = field(default_factory=dict)
    attestations: dict[str, LegalSourceRelationAttestation] = field(default_factory=dict)

    @property
    def trust(self) -> LegalCorpusTrust:
        """Read current local test trust and its separate source/reviewer keys."""
        return LegalCorpusTrust(
            reviewer_id="fixture-corpus-inventory-reviewer",
            reviewer_public_key_pem=self.inventory_key.public_pem().decode(),
            source_trust=LegalSourceTrust(
                profile_id="fictional-finite-legal-corpus",
                reviewer_id="fixture-source-text-reviewer",
                reviewer_public_key_pem=self.source_key.public_pem().decode(),
                recipient=self.recipient,
                rights_journal_path=self.path / "source-rights.sqlite3",
                holders=(
                    LegalSourceHolderKey(
                        holder=self.holder,
                        public_key_hex=self.holder_key.public_key.public_bytes_raw().hex(),
                    ),
                ),
                publishers=tuple(self.publishers.values()),
            ),
        )

    def version(
        self,
        label: str,
        *,
        target: LegalCitationTarget,
        level: LegalSourceLevel,
        quote: str,
        starts: date,
        known: date,
        ends: date | None = None,
        scope: LegalSourceScope | None = None,
        dependencies: tuple[LegalCorpusDependency, ...] = (),
        event_kind: Literal["text", "repeal"] = "text",
        language_role: Literal["original", "official_equivalent"] = "original",
        document_role: DocumentRole | None = "source_document",
    ) -> LegalCorpusVersion:
        """Capture native source bytes, grant exact use, sign and verify the source assertion."""
        resolved_scope = self.scope if scope is None else scope
        url = f"http://127.0.0.1/corpus/{label}"
        publisher = "Fictional Legislative Archive"
        body = f"<html><body><p>{escape(quote)}</p></body></html>".encode()
        observed = instant(known)
        capture = persist_http_document(
            cas=self.store,
            fact_log_root=self.path / "facts",
            source=DocSourceSpec(
                canonical_url=url,
                license="controlled fictional fixture",
                publisher=publisher,
                retrieved_at=observed,
                jurisdiction=resolved_scope.jurisdiction,
                language=target.language,
                source_type="controlled_fixture",
                document_role=document_role,
            ),
            mime="text/html",
            raw_bytes=body,
            transport=DocumentTransport(
                requested_url=url,
                final_url=url,
                redirect_chain=(),
                status_code=200,
                content_type="text/html",
                retrieved_at=observed,
                byte_size=len(body),
                max_bytes=8192,
            ),
            attempt=begin_document_capture(self.store, url),
        )
        assert capture.representation.normalized_ref is not None
        text = load_core_json_artifact(self.store, capture.representation.normalized_ref)["text"]
        offset = text.index(quote)
        self.publishers[url] = LegalSourcePublisher(
            canonical_url=url,
            publisher=publisher,
            source_class="controlled_fixture",
            citation_targets=(target,),
        )
        trust = self.trust.source_trust
        rights = SourceRightsJournal(
            trust.rights_journal_path,
            holder_keys={self.holder: self.holder_key.public_key.public_bytes_raw()},
        )
        use = SourceUseRequest(
            grant_id=label,
            source_id=capture.representation.doc_source_id,
            source_sha256=document_representation_sha256(capture.representation_ref),
            purpose=resolved_scope.purpose,
            audience=resolved_scope.audience,
            window=SourceDateWindow(start=date(2025, 1, 1), end=date(2028, 12, 31)),
        )
        now = datetime.now(UTC)
        grant = SourceUseGrant(
            **use.model_dump(),
            holder=self.holder,
            recipient=self.recipient,
            effects=("read", "derive", "release"),
            rights_revision=1,
            legal_profile="fictional",
            storage_profile="retained",
            issued_at=now - timedelta(days=2),
            effective_at=now - timedelta(days=1),
            expires_at=instant(date(2028, 12, 31)),
        )
        rights.issue(
            SignedSourceUseGrant(
                grant=grant,
                signature=self.holder_key.private_key.sign(grant.signature_payload()).hex(),
            )
        )
        attestation = LegalSourceRelationAttestation(
            profile_id=trust.profile_id,
            reviewer_id=trust.reviewer_id,
            target=target,
            scope=resolved_scope,
            level=level,
            source_ref=capture.representation_ref,
            source_use=use,
            span=DocumentSpan(
                locator=FragmentLocator(
                    anchor_kind=AnchorKind.PARAGRAPH,
                    offset_start=offset,
                    offset_end=offset + len(quote),
                ),
                quote=quote,
            ),
            canonical_url=url,
            publisher=publisher,
            doc_version_id=capture.representation.doc_version_id,
            raw_sha256=str(capture.representation.raw_ref.artifact_id),
            language_role=language_role,
            event_kind=event_kind,
            published_at=observed,
            known_at=observed,
            effective_from=starts,
            effective_until=ends,
        )
        self.attestations[label] = attestation
        relation_ref = self.relate(attestation)
        return LegalCorpusVersion(
            target=target,
            relation_ref=relation_ref,
            known_at=observed,
            effective_from=starts,
            effective_until=ends,
            event_kind=event_kind,
            dependencies=dependencies,
        )

    def relate(self, attestation: LegalSourceRelationAttestation) -> ArtifactRef:
        """Sign one fixture claim as the source reviewer and run the native verifier."""
        ref = persist_legal_source_attestation(self.store, attestation)
        self.store.sign_artifact(
            ref, Ed25519Signer(self.source_key.private_key), signer_identity=attestation.reviewer_id
        )
        return persist_legal_source_relation(
            self.store,
            LegalSourceRelationRequest(attestation_ref=ref),
            trust=self.trust.source_trust,
        )

    def sign_profile(self, profile: LegalCorpusProfile) -> ArtifactRef:
        """Persist and sign the independent finite legal inventory."""
        ref = persist_legal_corpus_profile(self.store, profile)
        self.store.sign_artifact(
            ref, Ed25519Signer(self.inventory_key.private_key), signer_identity=profile.reviewer_id
        )
        return ref


@dataclass(frozen=True, slots=True)
class LegalCorpusFixture:
    """Keep the native corpus producer, selected request and finite oracle inputs."""

    source: LegalCorpusSourceFixture
    profile: LegalCorpusProfile
    request: LegalCorpusReviewRequest
    review_ref: ArtifactRef
    versions: dict[str, LegalCorpusVersion]

    @property
    def store(self) -> FileSystemCAS:
        """Access the selected artifact store shared by later test consumers."""
        return self.source.store

    @property
    def trust(self) -> LegalCorpusTrust:
        """Access current local fixture trust including any controlled alternates."""
        return self.source.trust


def make_legal_corpus_fixture(
    tmp_path: Path,
    *,
    store: FileSystemCAS | None = None,
    start: date = date(2026, 7, 1),
    territory: str = "north",
    population: str = "residents",
    purpose: str = "legal-corpus-review",
) -> LegalCorpusFixture:
    """Build a six-level case with a revision, transition, and late repeal."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    source = LegalCorpusSourceFixture(
        store=FileSystemCAS(tmp_path / "cas") if store is None else store,
        path=tmp_path,
        scope=LegalSourceScope(
            domain="notice_policy",
            jurisdiction="TEST",
            territory=territory,
            population=population,
            purpose=purpose,
            audience="local-review",
        ),
        holder=SourceHolder(
            issuer_id="fixture-archive", tenant_id="fixture-publisher", cell_id="archive"
        ),
        recipient=SourceRecipient(tenant_id="local-research", cell_id="review", subject="analyst"),
    )
    initial = start - timedelta(days=10)
    change = start + timedelta(days=31)
    effective_repeal = start + timedelta(days=62)
    end = start + timedelta(days=92)
    route = (
        LegalCorpusDependency(requirement_id="charter", kind="reference"),
        LegalCorpusDependency(requirement_id="notice_exception", kind="exception"),
        LegalCorpusDependency(requirement_id="cross_border", kind="reference"),
    )

    def add(
        label: str,
        act: str,
        version: str,
        identifier: str,
        level: LegalSourceLevel,
        quote: str,
        starts: date = start,
        known: date = initial,
        dependencies: tuple[LegalCorpusDependency, ...] = (),
        event_kind: Literal["text", "repeal"] = "text",
        ends: date | None = None,
    ) -> LegalCorpusVersion:
        return source.version(
            label,
            target=LegalCitationTarget(
                act_id=act, version_id=version, provision_id=identifier, language="en"
            ),
            level=level,
            quote=quote,
            starts=starts,
            known=known,
            ends=ends,
            dependencies=dependencies,
            event_kind=event_kind,
        )

    versions = {
        "charter": add(
            "charter",
            "charter",
            "c1",
            "article-4",
            "constitutional",
            "A notice duty has regional limits.",
        ),
        "cross_border": add(
            "cross-border",
            "public-cooperation",
            "x1",
            "article-9",
            "international",
            "Cross-border publication requires a controlled channel.",
        ),
        "definition": add(
            "definition",
            "notice-act",
            "n1",
            "section-2",
            "statute",
            "A resident includes a person with a recorded home.",
        ),
        "exception": add(
            "exception",
            "delegated-notice",
            "e1",
            "section-2",
            "delegated",
            "The safety exception uses resident as defined in Notice Act section 2.",
            dependencies=(LegalCorpusDependency(requirement_id="definition", kind="definition"),),
        ),
        "procedure": add(
            "procedure",
            "office-manual",
            "p1",
            "item-7",
            "internal",
            "Keep the public notice copy in the register.",
        ),
        "transition": add(
            "transition",
            "transition-order",
            "t1",
            "annex-5",
            "interagency",
            "Open applications keep the previous notice window.",
            starts=change,
            ends=end,
        ),
        "notice_v1": add(
            "notice-v1",
            "notice-act",
            "n1",
            "section-8",
            "statute",
            "Give notice fourteen days in advance.",
            dependencies=route,
        ),
        "notice_v2": add(
            "notice-v2",
            "notice-act",
            "n2",
            "section-8",
            "statute",
            "Give notice twenty-one days in advance.",
            starts=change,
            known=change - timedelta(days=7),
            dependencies=(
                *route,
                LegalCorpusDependency(
                    requirement_id="notice_transition",
                    kind="transition",
                    effective_from=change,
                    effective_until=end,
                ),
            ),
        ),
        "repeal": add(
            "repeal",
            "notice-act",
            "repeal",
            "section-8",
            "statute",
            "The notice requirement is withdrawn.",
            starts=effective_repeal,
            known=end + timedelta(days=4),
            event_kind="repeal",
        ),
        "future": add(
            "future",
            "notice-act",
            "n3",
            "section-8",
            "statute",
            "Give notice thirty days in advance.",
            starts=end + timedelta(days=31),
            known=change + timedelta(days=7),
            dependencies=route,
        ),
    }
    profile = LegalCorpusProfile(
        profile_id=source.trust.source_trust.profile_id,
        reviewer_id=source.trust.reviewer_id,
        scope=source.scope,
        actions=(
            LegalCorpusAction(action_id="publish_notice", requirements=("notice_rule",)),
            LegalCorpusAction(action_id="retain_records", requirements=("procedure",)),
        ),
        requirements=tuple(
            LegalCorpusRequirement(
                requirement_id=key, level=level, versions=tuple(versions[v] for v in selected)
            )
            for key, level, selected in (
                ("charter", "constitutional", ("charter",)),
                ("cross_border", "international", ("cross_border",)),
                ("definition", "statute", ("definition",)),
                ("notice_exception", "delegated", ("exception",)),
                ("notice_rule", "statute", ("notice_v1", "notice_v2", "repeal", "future")),
                ("notice_transition", "interagency", ("transition",)),
                ("procedure", "internal", ("procedure",)),
            )
        ),
    )
    request = LegalCorpusReviewRequest(
        profile_ref=source.sign_profile(profile),
        relation_refs=tuple(v.relation_ref for v in versions.values()),
        start=start,
        end=end,
        knowledge_cutoff=instant(end - timedelta(days=1)),
    )
    ref = execute_legal_corpus_review(source.store, request, trust=source.trust)
    return LegalCorpusFixture(source, profile, request, ref, versions)
