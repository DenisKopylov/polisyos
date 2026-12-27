"""Read scoped thresholds through the real corpus, source-rights, and Lex owners."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import duckdb
import pytest

from polisyos.core.artifacts import Ed25519Signer, FileSystemCAS, KeyPair
from polisyos.data_forge.read_api.legal import (
    LegalSourceRelationVerificationMissingError,
    read_legal_source_relation,
)
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseRevocation,
    SourceRightsJournal,
    SourceUseRevocation,
)
from polisyos.lex.knowledge.store import LegalKnowledgeStore
from polisyos.lex.knowledge.threshold_review import (
    LegalThresholdReviewAccess,
    LegalThresholdReviewError,
    LegalThresholdStatement,
    persist_legal_threshold_statement,
)
from polisyos.lex.normpack.corpus_review import execute_legal_corpus_review
from tests._helpers.legal_corpus_review import instant, make_legal_corpus_fixture

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts import ArtifactRef
    from tests._helpers.legal_corpus_review import LegalCorpusFixture


def _sign_statement(
    access: LegalThresholdReviewAccess,
    statement: LegalThresholdStatement,
    key: KeyPair,
) -> ArtifactRef:
    ref = persist_legal_threshold_statement(access.cas, statement)
    access.cas.sign_artifact(
        ref, Ed25519Signer(key.private_key), signer_identity=statement.reviewer_id
    )
    return ref


def _bind(
    corpus: LegalCorpusFixture,
    *,
    legal_day: date,
    version_label: str,
    value: float,
) -> tuple[LegalThresholdReviewAccess, LegalThresholdStatement, KeyPair]:
    version = corpus.versions[version_label]
    key = KeyPair.generate()
    attested = LegalThresholdStatement(
        reviewer_id="fictional-independent-rule-reviewer",
        corpus_review_ref=corpus.review_ref,
        source_relation_ref=version.relation_ref,
        action_id="publish_notice",
        requirement_id="notice_rule",
        scope=corpus.source.scope,
        target=version.target,
        reviewed_at=corpus.request.knowledge_cutoff,
        review_valid_until=datetime.now(UTC) + timedelta(days=30),
        threshold_id="notice-days",
        fact_id="notice-fact",
        doc_id="notice-doc-" + version.target.version_id,
        metric="notice_days",
        operator="gte",
        values=(Decimal(str(value)),),
        source_value_decimal=Decimal(str(value)),
        source_value_text="",
        unit="day",
        applies_to="residents",
        condition="applicable",
        excluded_populations=("temporary visitors",),
    )
    access = LegalThresholdReviewAccess(
        cas=corpus.store,
        corpus_trust=corpus.trust,
        corpus_profile_ref=corpus.request.profile_ref,
        scope=attested.scope,
        action_id=attested.action_id,
        as_of=legal_day,
        knowledge_cutoff=corpus.request.knowledge_cutoff,
        reviewer_id=attested.reviewer_id,
        reviewer_public_key_pem=key.public_pem().decode(),
        statement_refs=(),
        allow_controlled_fixture=True,
    )
    ref = _sign_statement(access, attested, key)
    return replace(access, statement_refs=((attested.threshold_id, ref),)), attested, key


def _write_graph(db: Path, statement: LegalThresholdStatement) -> None:
    with duckdb.connect(str(db)) as con:
        con.execute(
            """
            CREATE TABLE lex_facts (
                fact_id VARCHAR, doc_id VARCHAR, doc_family_id VARCHAR,
                version_id VARCHAR, provision_anchor VARCHAR, jurisdiction VARCHAR,
                top_domain VARCHAR, trust_tier VARCHAR
            )
            """
        )
        con.execute(
            """
            CREATE TABLE lex_rule_thresholds (
                threshold_id VARCHAR, fact_id VARCHAR, metric VARCHAR, operator VARCHAR,
                value_decimal DOUBLE, value_text VARCHAR, unit VARCHAR, applies_to VARCHAR
            )
            """
        )
        con.execute(
            "INSERT INTO lex_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                statement.fact_id,
                statement.doc_id,
                statement.target.act_id,
                statement.target.version_id,
                statement.target.provision_id,
                statement.scope.jurisdiction,
                statement.scope.domain,
                "normative_fact",
            ],
        )
        con.execute(
            "INSERT INTO lex_rule_thresholds VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                statement.threshold_id,
                statement.fact_id,
                statement.metric,
                statement.operator,
                statement.source_value_decimal,
                statement.source_value_text,
                statement.unit,
                statement.applies_to,
            ],
        )


def _review_as_known_at(corpus: LegalCorpusFixture, day: date) -> LegalCorpusFixture:
    request = corpus.request.model_copy(update={"knowledge_cutoff": instant(day)})
    review_ref = execute_legal_corpus_review(corpus.store, request, trust=corpus.trust)
    return replace(corpus, request=request, review_ref=review_ref)


def _resolve_threshold_at(
    tmp_path: Path,
    corpus: LegalCorpusFixture,
    *,
    legal_day: date,
    version_label: str,
    value: float,
    case: str,
):
    access, statement, _ = _bind(
        corpus, legal_day=legal_day, version_label=version_label, value=value
    )
    db = tmp_path / f"{case}.duckdb"
    _write_graph(db, statement)
    store = LegalKnowledgeStore(db, tmp_path, threshold_review=access)
    try:
        return store.resolve_rule_threshold(threshold_id=statement.threshold_id)
    finally:
        store.close()


def test_signed_threshold_cold_read_and_scope_boundary(tmp_path: Path) -> None:
    corpus = make_legal_corpus_fixture(tmp_path)
    access, statement, _ = _bind(
        corpus, legal_day=date(2026, 7, 15), version_label="notice_v1", value=14.0
    )
    db = tmp_path / "lex.duckdb"
    _write_graph(db, statement)

    unconfigured_store = LegalKnowledgeStore(db, tmp_path)
    try:
        with pytest.raises(LegalSourceRelationVerificationMissingError):
            unconfigured_store.resolve_rule_threshold(threshold_id=statement.threshold_id)
    finally:
        unconfigured_store.close()

    cold_access = replace(access, cas=FileSystemCAS(tmp_path / "cas"))
    store = LegalKnowledgeStore(db, tmp_path, threshold_review=cold_access)
    try:
        result = store.evaluate_rule_threshold(
            threshold_id=statement.threshold_id,
            candidate_value=336,
            candidate_unit="hour",
            applies_to=statement.applies_to,
            as_of=access.as_of.isoformat(),
        )
        assert result.status == "admitted"
        assert result.normalized_candidate_value == result.normalized_threshold_value == 14
        assert result.review_basis is not None
        assert result.review_basis.source_class == "controlled_fixture"
        assert result.review_basis.source_relation_ref == statement.source_relation_ref
        assert result.review_basis.statement_ref == access.statement_refs[0][1]
        assert result.review_basis.knowledge_cutoff == corpus.request.knowledge_cutoff
        assert result.review_basis.scope == statement.scope
        assert result.review_basis.review_valid_until == statement.review_valid_until
        assert "lawfulness_of_action" in result.review_basis.may_not_use_for

        refuted = store.evaluate_rule_threshold(
            threshold_id=statement.threshold_id,
            candidate_value=13.9999999999,
            candidate_unit="day",
            applies_to=statement.applies_to,
        )
        assert refuted.reason == "threshold_violated"
        with pytest.raises(
            LegalThresholdReviewError, match="legal_threshold_query_scope_or_time_mismatch"
        ):
            store.resolve_rule_threshold(
                threshold_id=statement.threshold_id, applies_to="residents temporary visitors"
            )

        temporal = store.resolve_threshold_temporal_competence(
            threshold_id=statement.threshold_id, as_of=access.as_of.isoformat()
        )
        assert temporal.status == "in_force"
        assert temporal.review_basis == result.review_basis
        assert temporal.effective_to == "2026-08-01"
    finally:
        store.close()

    official_only = LegalKnowledgeStore(
        db, tmp_path, threshold_review=replace(access, allow_controlled_fixture=False)
    )
    try:
        with pytest.raises(LegalThresholdReviewError, match="controlled_fixture_not_admitted"):
            official_only.resolve_rule_threshold(threshold_id=statement.threshold_id)
    finally:
        official_only.close()


def test_legal_and_knowledge_time_select_different_verified_thresholds(
    tmp_path: Path,
) -> None:
    start = date(2026, 5, 1)
    corpus = make_legal_corpus_fixture(tmp_path, start=start)
    change_day = start + timedelta(days=31)
    v2_known_day = start + timedelta(days=24)

    before_v2_known = _review_as_known_at(corpus, v2_known_day - timedelta(days=1))
    after_v2_known = _review_as_known_at(corpus, v2_known_day)
    before_cutoff = _resolve_threshold_at(
        tmp_path,
        before_v2_known,
        legal_day=change_day,
        version_label="notice_v1",
        value=14,
        case="before-v2-known",
    )
    after_cutoff = _resolve_threshold_at(
        tmp_path,
        after_v2_known,
        legal_day=change_day,
        version_label="notice_v2",
        value=21,
        case="after-v2-known",
    )
    prior_legal_date = _resolve_threshold_at(
        tmp_path,
        after_v2_known,
        legal_day=change_day - timedelta(days=1),
        version_label="notice_v1",
        value=14,
        case="before-v2-effective",
    )

    assert before_cutoff is not None and before_cutoff.value_decimal == 14
    assert before_cutoff.review_basis is not None
    assert before_cutoff.review_basis.as_of == change_day
    assert before_cutoff.review_basis.knowledge_cutoff == instant(v2_known_day - timedelta(days=1))
    assert after_cutoff is not None and after_cutoff.value_decimal == 21
    assert after_cutoff.review_basis is not None
    assert after_cutoff.review_basis.as_of == change_day
    assert after_cutoff.review_basis.knowledge_cutoff == instant(v2_known_day)
    assert prior_legal_date is not None and prior_legal_date.value_decimal == 14
    assert prior_legal_date.review_basis is not None
    assert prior_legal_date.review_basis.knowledge_cutoff == instant(v2_known_day)

    repeal_day = start + timedelta(days=62)
    repeal_known_day = start + timedelta(days=96)
    before_repeal_known = _review_as_known_at(corpus, repeal_known_day - timedelta(days=1))
    after_repeal_known = _review_as_known_at(corpus, repeal_known_day)
    before_repeal = _resolve_threshold_at(
        tmp_path,
        before_repeal_known,
        legal_day=repeal_day,
        version_label="notice_v2",
        value=21,
        case="before-repeal-known",
    )
    after_repeal_legal_but_before_effective = _resolve_threshold_at(
        tmp_path,
        after_repeal_known,
        legal_day=repeal_day - timedelta(days=1),
        version_label="notice_v2",
        value=21,
        case="before-repeal-effective",
    )

    assert before_repeal is not None and before_repeal.value_decimal == 21
    assert before_repeal.review_basis is not None
    assert before_repeal.review_basis.knowledge_cutoff == instant(
        repeal_known_day - timedelta(days=1)
    )
    assert after_repeal_legal_but_before_effective is not None
    assert after_repeal_legal_but_before_effective.value_decimal == 21
    assert after_repeal_legal_but_before_effective.review_basis is not None
    assert after_repeal_legal_but_before_effective.review_basis.as_of == repeal_day - timedelta(
        days=1
    )

    access, statement, _ = _bind(
        after_repeal_known, legal_day=repeal_day, version_label="notice_v2", value=21
    )
    db = tmp_path / "after-repeal-effective.duckdb"
    _write_graph(db, statement)
    store = LegalKnowledgeStore(db, tmp_path, threshold_review=access)
    try:
        with pytest.raises(
            LegalThresholdReviewError,
            match="legal_threshold_corpus_action_basis_unresolved",
        ):
            store.resolve_rule_threshold(threshold_id=statement.threshold_id)
    finally:
        store.close()


def test_threshold_rejects_same_value_wrong_subject_signature_and_exceptions(
    tmp_path: Path,
) -> None:
    corpus = make_legal_corpus_fixture(tmp_path)
    access, statement, key = _bind(
        corpus, legal_day=date(2026, 7, 15), version_label="notice_v1", value=14.0
    )
    db = tmp_path / "lex.duckdb"
    _write_graph(db, statement)

    for change, reason in (
        ({"condition": "exception_applies"}, "legal_threshold_condition_not_applicable"),
        (
            {"review_valid_until": access.knowledge_cutoff + timedelta(days=1)},
            "legal_threshold_statement_expired",
        ),
        (
            {"source_relation_ref": corpus.versions["exception"].relation_ref},
            "legal_threshold_source_relation_mismatch",
        ),
        (
            {"reviewed_at": access.knowledge_cutoff + timedelta(seconds=1)},
            "legal_threshold_knowledge_cutoff_mismatch",
        ),
    ):
        changed = LegalThresholdStatement.model_validate({**statement.model_dump(), **change})
        ref = _sign_statement(access, changed, key)
        changed_access = replace(access, statement_refs=((statement.threshold_id, ref),))
        store = LegalKnowledgeStore(db, tmp_path, threshold_review=changed_access)
        try:
            with pytest.raises(LegalThresholdReviewError, match=reason):
                store.resolve_rule_threshold(threshold_id=statement.threshold_id)
        finally:
            store.close()

    unsigned = persist_legal_threshold_statement(
        access.cas, statement.model_copy(update={"condition": "unresolved"})
    )
    unsigned_access = replace(access, statement_refs=((statement.threshold_id, unsigned),))
    store = LegalKnowledgeStore(db, tmp_path, threshold_review=unsigned_access)
    try:
        with pytest.raises(LegalThresholdReviewError, match="signature_required"):
            store.resolve_rule_threshold(threshold_id=statement.threshold_id)
    finally:
        store.close()

    with duckdb.connect(str(db)) as con:
        con.execute("UPDATE lex_rule_thresholds SET applies_to = 'temporary visitors'")
    store = LegalKnowledgeStore(db, tmp_path, threshold_review=access)
    try:
        with pytest.raises(
            LegalThresholdReviewError, match="legal_threshold_graph_statement_mismatch"
        ):
            store.resolve_rule_threshold(threshold_id=statement.threshold_id)
    finally:
        store.close()


def test_edited_rule_and_later_source_revocation_invalidate_selected_assessment(
    tmp_path: Path,
) -> None:
    corpus = make_legal_corpus_fixture(tmp_path)
    access, statement, _ = _bind(
        corpus, legal_day=date(2026, 7, 15), version_label="notice_v1", value=14.0
    )
    db = tmp_path / "lex.duckdb"
    _write_graph(db, statement)
    old_review = LegalKnowledgeStore(db, tmp_path, threshold_review=access)
    try:
        assert old_review.resolve_rule_threshold(threshold_id=statement.threshold_id) is not None
        stale = LegalKnowledgeStore(
            db, tmp_path, threshold_review=replace(access, as_of=date(2026, 8, 1))
        )
        try:
            with pytest.raises(
                LegalThresholdReviewError, match="legal_threshold_source_relation_mismatch"
            ):
                stale.resolve_rule_threshold(threshold_id=statement.threshold_id)
        finally:
            stale.close()
    finally:
        old_review.close()

    current_access, current_statement, _ = _bind(
        corpus, legal_day=date(2026, 8, 1), version_label="notice_v2", value=21.0
    )
    new_db = tmp_path / "reissued-lex.duckdb"
    _write_graph(new_db, current_statement)
    current_review = LegalKnowledgeStore(new_db, tmp_path, threshold_review=current_access)
    try:
        result = current_review.evaluate_rule_threshold(
            threshold_id=statement.threshold_id,
            candidate_value=14,
            candidate_unit="day",
            applies_to=statement.applies_to,
        )
        assert result.status == "blocked" and result.reason == "threshold_violated"
        assert result.normalized_threshold_value == 21
        original = read_legal_source_relation(
            corpus.store, current_statement.source_relation_ref, trust=corpus.trust.source_trust
        )
        rights = SourceRightsJournal(
            corpus.trust.source_trust.rights_journal_path,
            holder_keys={
                corpus.source.holder: corpus.source.holder_key.public_key.public_bytes_raw()
            },
        )
        revocation = SourceUseRevocation(
            grant_id=original.source_use.grant_id,
            grant_event_sha256=original.source_grant_sha256,
            holder=corpus.source.holder,
            rights_revision=2,
            reason="fictional_revocation",
            issued_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        rights.revoke(
            SignedSourceUseRevocation(
                revocation=revocation,
                signature=corpus.source.holder_key.private_key.sign(
                    revocation.signature_payload()
                ).hex(),
            )
        )
        with pytest.raises(ValueError, match="legal_corpus_replay_mismatch"):
            current_review.resolve_rule_threshold(threshold_id=statement.threshold_id)
    finally:
        current_review.close()

    # The combined retained corpus used the now-revoked rendition, so replay
    # refuses. Its original signed statement is still addressable for audit.
    historic_ref = access.statement_refs[0][1]
    assert access.cas.get_manifest(historic_ref).artifact_schema.name == "lex.threshold_review"
    reopened = LegalKnowledgeStore(db, tmp_path, threshold_review=access)
    try:
        with pytest.raises(ValueError, match="legal_corpus_replay_mismatch"):
            reopened.resolve_rule_threshold(threshold_id=statement.threshold_id)
    finally:
        reopened.close()
