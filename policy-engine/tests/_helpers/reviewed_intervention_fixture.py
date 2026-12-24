"""Build a separately reviewed fictional legal corpus for intervention tests."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

import duckdb

from polisyos.core.artifacts import Ed25519Signer, FileSystemCAS, KeyPair
from polisyos.data_forge.read_api.legal import LegalCitationTarget, LegalSourceScope
from polisyos.fabric.ingestion.source_rights import SourceHolder, SourceRecipient
from polisyos.lex.knowledge import LegalKnowledgeStore
from polisyos.lex.knowledge.threshold_review import (
    LegalThresholdReviewAccess,
    LegalThresholdStatement,
    persist_legal_threshold_statement,
)
from polisyos.lex.normpack.corpus_review import (
    LegalCorpusAction,
    LegalCorpusProfile,
    LegalCorpusRequirement,
    LegalCorpusReviewRequest,
    execute_legal_corpus_review,
)
from tests._helpers.legal_corpus_review import LegalCorpusSourceFixture, instant

if TYPE_CHECKING:
    from pathlib import Path


@dataclass(frozen=True, slots=True)
class FictionalThreshold:
    """Declare a fixture norm and a separate synthetic correspondence label."""

    law_token: str
    threshold_id: str
    subject_id: str
    ratio: str
    quantity: str


FICTIONAL_THRESHOLDS = (
    FictionalThreshold(
        "budget_law",
        "fixture-budget-allocation",
        "alpha",
        "0.25",
        "budget allocation ratio",
    ),
    FictionalThreshold(
        "procurement_decree",
        "fixture-procurement-shock",
        "beta",
        "0.90",
        "procurement shock ratio",
    ),
    FictionalThreshold(
        "tax_relief_statute", "fixture-tax-relief", "gamma", "0.30", "tax relief rate"
    ),
    FictionalThreshold(
        "future_relief_law",
        "fixture-future-benefit",
        "data_only_new_subject",
        "0.35",
        "future relief ratio",
    ),
)


@dataclass(frozen=True, slots=True)
class ReviewedInterventionFixture:
    """Retain the review access and the separate local database to reopen."""

    database: Path
    access: LegalThresholdReviewAccess

    @property
    def store(self) -> FileSystemCAS:
        """Return the exact artifact store used by the evidence owners."""
        return self.access.cas

    @property
    def as_of(self) -> str:
        """Return the date presented to the threshold consumer."""
        return self.access.as_of.isoformat()

    def open_lex(self) -> LegalKnowledgeStore:
        """Open the read-only graph and attach its independently reviewed scope."""
        return LegalKnowledgeStore(
            self.database, self.database.parent, threshold_review=self.access
        )


def make_reviewed_intervention_fixture(root: Path) -> ReviewedInterventionFixture:
    """Persist a four-rule local corpus and bind signed conditions to its graph rows."""
    start = date(2026, 7, 1)
    cutoff = instant(date(2026, 7, 10))
    action_id = "review-local-interventions"
    source = LegalCorpusSourceFixture(
        store=FileSystemCAS(root / "cas"),
        path=root,
        scope=LegalSourceScope(
            domain="fictional_intervention_controls",
            jurisdiction="TEST",
            territory="fixture-zone",
            population="participating agencies",
            purpose="local-intervention-candidate-review",
            audience="local-review",
        ),
        holder=SourceHolder(
            issuer_id="fixture-intervention-archive",
            tenant_id="fixture-publisher",
            cell_id="archive",
        ),
        recipient=SourceRecipient(tenant_id="local-research", cell_id="review", subject="analyst"),
    )
    versions = {
        rule.threshold_id: source.version(
            rule.threshold_id,
            target=LegalCitationTarget(
                act_id="fictional-" + rule.law_token,
                version_id="fictional-1",
                provision_id=rule.threshold_id + "-clause",
                language="en",
            ),
            level="statute",
            quote=f"For participating agencies, cap the {rule.quantity} at {rule.ratio}.",
            starts=start,
            known=date(2026, 6, 30),
        )
        for rule in FICTIONAL_THRESHOLDS
    }
    trust = source.trust
    profile = LegalCorpusProfile(
        profile_id=trust.source_trust.profile_id,
        reviewer_id=trust.reviewer_id,
        scope=source.scope,
        actions=(LegalCorpusAction(action_id=action_id, requirements=tuple(versions)),),
        requirements=tuple(
            LegalCorpusRequirement(requirement_id=threshold_id, level="statute", versions=(row,))
            for threshold_id, row in versions.items()
        ),
    )
    profile_ref = source.sign_profile(profile)
    corpus_ref = execute_legal_corpus_review(
        source.store,
        LegalCorpusReviewRequest(
            profile_ref=profile_ref,
            relation_refs=tuple(row.relation_ref for row in versions.values()),
            start=start,
            end=date(2026, 8, 1),
            knowledge_cutoff=cutoff,
        ),
        trust=trust,
    )
    reviewer = "fixture-independent-intervention-rule-reviewer"
    key = KeyPair.generate()
    statements = tuple(
        LegalThresholdStatement(
            reviewer_id=reviewer,
            corpus_review_ref=corpus_ref,
            source_relation_ref=versions[rule.threshold_id].relation_ref,
            action_id=action_id,
            requirement_id=rule.threshold_id,
            scope=source.scope,
            target=versions[rule.threshold_id].target,
            reviewed_at=cutoff,
            review_valid_until=instant(date(2028, 1, 1)),
            threshold_id=rule.threshold_id,
            fact_id=rule.threshold_id + "-fact",
            doc_id=rule.threshold_id + "-doc",
            metric=rule.threshold_id + "-ratio",
            operator="lte",
            values=(Decimal(rule.ratio),),
            source_value_decimal=Decimal(rule.ratio),
            source_value_text="",
            unit="ratio",
            applies_to=source.scope.population,
            condition="applicable",
            excluded_populations=("visiting observers",),
        )
        for rule in FICTIONAL_THRESHOLDS
    )
    refs = []
    for statement in statements:
        ref = persist_legal_threshold_statement(source.store, statement)
        source.store.sign_artifact(ref, Ed25519Signer(key.private_key), signer_identity=reviewer)
        refs.append((statement.threshold_id, ref))
    database = root / "fictional-interventions.duckdb"
    _write_graph(database, statements)
    return ReviewedInterventionFixture(
        database=database,
        access=LegalThresholdReviewAccess(
            cas=source.store,
            corpus_trust=trust,
            corpus_profile_ref=profile_ref,
            scope=source.scope,
            action_id=action_id,
            as_of=start,
            knowledge_cutoff=cutoff,
            reviewer_id=reviewer,
            reviewer_public_key_pem=key.public_pem().decode(),
            statement_refs=tuple(refs),
            allow_controlled_fixture=True,
        ),
    )


def _write_graph(database: Path, statements: tuple[LegalThresholdStatement, ...]) -> None:
    """Materialize graph candidates in the Lex read schema."""
    with duckdb.connect(str(database)) as con:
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
        con.executemany(
            "INSERT INTO lex_facts VALUES (?, ?, ?, ?, ?, ?, ?, 'search_candidate')",
            [
                (
                    row.fact_id,
                    row.doc_id,
                    row.target.act_id,
                    row.target.version_id,
                    row.target.provision_id,
                    row.scope.jurisdiction,
                    row.scope.domain,
                )
                for row in statements
            ],
        )
        con.executemany(
            "INSERT INTO lex_rule_thresholds VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    row.threshold_id,
                    row.fact_id,
                    row.metric,
                    row.operator,
                    row.source_value_decimal,
                    row.source_value_text,
                    row.unit,
                    row.applies_to,
                )
                for row in statements
            ],
        )
