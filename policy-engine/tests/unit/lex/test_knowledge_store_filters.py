from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any, Final

import duckdb
import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.contracts import epoch as epoch_contract
from polisyos.data_forge.domains.legal.source_relation import (
    LegalSourceRelationVerificationMissingError,
)
from polisyos.lex.knowledge.store import LegalKnowledgeStore
from polisyos.lex.knowledge.types import LegalFact, LegalFactResult, LegalRuleThresholdRow
from polisyos.runtime.quality import semantic_epoch


def test_lex_fact_and_threshold_dtos_keep_unselected_jurisdiction_unknown() -> None:
    fact = LegalFact(
        fact_id="fact-unknown",
        subject_id="subject",
        predicate="requires",
        object_id="permit",
        fact_text="A permit is required.",
        confidence=0.8,
        norm_type="obligation",
        doc_id="doc-unknown",
        doc_reestr_code="doc-unknown",
    )
    fact_result = LegalFactResult(
        fact_id="fact-unknown",
        subject_name="Agency",
        predicate="requires",
        object_name="permit",
        fact_text="A permit is required.",
        confidence=0.8,
        norm_type="obligation",
        doc_name="Unknown scope act",
        doc_reestr_code="doc-unknown",
        provision_citation="Article 1",
        similarity=1.0,
    )
    threshold = LegalRuleThresholdRow(
        threshold_id="threshold-unknown",
        fact_id="fact-unknown",
        metric="permit_rate",
        operator="<=",
    )

    assert fact.jurisdiction is None
    assert fact_result.jurisdiction is None
    assert threshold.jurisdiction is None
    explicit = LegalFactResult.model_validate(
        {
            **fact_result.model_dump(),
            "fact_id": "fact-explicit",
            "doc_name": "UA act",
            "doc_reestr_code": "ua-act",
            "jurisdiction": " UA ",
        }
    )
    blank = LegalFactResult.model_validate({**fact_result.model_dump(), "jurisdiction": "   "})
    assert explicit.jurisdiction == "UA"
    assert blank.jurisdiction is None


@pytest.mark.parametrize(
    ("schema_has_jurisdiction", "jurisdiction_value", "expected"),
    [
        (True, None, None),  # Fresh nullable schema, scope not supplied.
        (True, "", None),  # Legacy blank is still unresolved.
        (True, "UA", "UA"),  # Explicit historical scope remains intact.
        (False, None, None),  # Old schema with no scope column stays unknown.
    ],
)
def test_direct_lex_fact_read_preserves_unknown_and_explicit_jurisdiction(
    tmp_path: Path,
    schema_has_jurisdiction: bool,
    jurisdiction_value: str | None,
    expected: str | None,
) -> None:
    db_path = tmp_path / "jurisdiction-projection.duckdb"
    jurisdiction_column = ", jurisdiction VARCHAR" if schema_has_jurisdiction else ""
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            f"""
            CREATE TABLE lex_facts (
                fact_id VARCHAR,
                subject_en VARCHAR,
                predicate VARCHAR,
                object_en VARCHAR,
                fact_text VARCHAR,
                confidence DOUBLE,
                norm_type VARCHAR,
                trust_tier VARCHAR,
                condition_text_uk VARCHAR,
                exception_text_uk VARCHAR,
                source_quote_uk VARCHAR
                {jurisdiction_column}
            )
            """
        )
        if schema_has_jurisdiction:
            con.execute(
                "INSERT INTO lex_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    "fact-1",
                    "Agency",
                    "requires",
                    "permit",
                    "A permit is required.",
                    0.9,
                    "obligation",
                    "search_candidate",
                    "",
                    "",
                    "",
                    jurisdiction_value,
                ],
            )
        else:
            con.execute(
                "INSERT INTO lex_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    "fact-1",
                    "Agency",
                    "requires",
                    "permit",
                    "A permit is required.",
                    0.9,
                    "obligation",
                    "search_candidate",
                    "",
                    "",
                    "",
                ],
            )

    store = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path / "index")
    try:
        rows = store.text_search_facts("permit", trust_tier="search_candidate")
    finally:
        store.close()

    assert len(rows) == 1
    assert rows[0].jurisdiction == expected


@pytest.mark.parametrize(("jurisdiction", "expected"), [(None, None), ("UA", "UA")])
def test_direct_threshold_row_read_does_not_invent_jurisdiction(
    tmp_path: Path,
    jurisdiction: str | None,
    expected: str | None,
) -> None:
    db_path = tmp_path / "threshold-jurisdiction.duckdb"
    with duckdb.connect(str(db_path)):
        pass
    store = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path / "index")
    try:
        threshold = store._to_rule_threshold_row(
            (
                "threshold-1",
                "fact-1",
                "permit_rate",
                "<=",
                0.5,
                "0.5",
                "ratio",
                "operators",
                "",
                "",
                "",
                "",
                "Article 1",
                jurisdiction,
                "",
                "obligation",
                "obligation",
                "",
                "",
                "unknown",
                "search_candidate",
            )
        )
    finally:
        store.close()

    assert threshold.jurisdiction == expected


def _seed_provision_search_db(db_path: Path) -> None:
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            CREATE TABLE lex_provisions (
                provision_id VARCHAR,
                doc_id VARCHAR,
                version_id VARCHAR,
                doc_name VARCHAR,
                doc_reestr_code VARCHAR,
                anchor_path VARCHAR,
                citation_label VARCHAR,
                kind VARCHAR,
                provision_text VARCHAR,
                struct_kind VARCHAR,
                section_role VARCHAR,
                legal_unit_subtype VARCHAR,
                route_class VARCHAR,
                empty_spo_retry_eligible BOOLEAN,
                audit_miss_prone BOOLEAN,
                reference_bearing BOOLEAN,
                threshold_bearing BOOLEAN,
                fallback_allowed_for_reasoning BOOLEAN,
                jurisdiction VARCHAR,
                effective_from VARCHAR,
                effective_to VARCHAR,
                effective_to_status VARCHAR,
                temporal_resolution_status VARCHAR
            )
            """
        )
        rows = [
            (
                "p1",
                "act-1",
                "v1",
                "Budget law",
                "UA-BUDGET",
                "art:1/pt:1",
                "Article 1, point 1",
                "article",
                "Budget rate is 50%_target. The authority must publish reports.",
                "point",
                "obligation",
                "budget",
                "reporting",
                False,
                False,
                False,
                False,
                False,
                "UA",
                "2024-01-01",
                "2025-12-31",
                "bounded",
                "resolved",
            ),
            (
                "p2",
                "act-1",
                "v2",
                "Budget law",
                "UA-BUDGET",
                "art:1/pt:2",
                "Article 1, point 2",
                "article",
                "Budget rate is 50X_target. The authority may publish reports.",
                "point",
                "permission",
                "budget",
                "reporting",
                False,
                False,
                False,
                False,
                False,
                "UA",
                "2025-01-01",
                "",
                "open",
                "resolved",
            ),
            (
                "p3",
                "act-1",
                "v2",
                "Budget law",
                "UA-BUDGET",
                "art:2/pt:1",
                "Article 2, point 1",
                "exception",
                "Exception: the first point does not apply to emergency funds.",
                "point",
                "exception",
                "budget",
                "reporting",
                False,
                False,
                False,
                False,
                False,
                "UA",
                "2025-01-01",
                "",
                "unknown",
                "unresolved",
            ),
        ]
        con.executemany(
            "INSERT INTO lex_provisions VALUES (" + ",".join("?" for _ in rows[0]) + ")", rows
        )


def test_provision_search_modes_keep_exact_quotes_filters_and_residuals(tmp_path: Path) -> None:
    from polisyos.lex.knowledge.search import LegalKnowledgeGraph

    db_path = tmp_path / "provisions.duckdb"
    _seed_provision_search_db(db_path)
    graph = LegalKnowledgeGraph(db_path=db_path, index_dir=tmp_path / "no-index")
    try:
        exact = graph.search_provisions_trace(
            "p1",
            mode="exact_reference",
            top_k=1,
            jurisdiction="ua",
            as_of="2025-06-01",
            provision_type="article",
            legal_unit_subtype="budget",
        )
        assert exact.status == "complete"
        assert exact.candidate_count_basis == "query_match_set"
        assert exact.candidate_total == 1 and exact.remaining_candidates == 0
        assert exact.filters.jurisdiction == "UA"
        assert exact.filters.as_of == "2025-06-01"
        assert exact.results[0].doc_id == "act-1"
        assert exact.results[0].version_id == "v1"
        assert exact.results[0].anchor_path == "art:1/pt:1"
        assert exact.results[0].citation_label == "Article 1, point 1"
        assert exact.results[0].source_quote == (
            "Budget rate is 50%_target. The authority must publish reports."
        )
        assert exact.results[0].quote_source == "lex_provisions.provision_text"

        literal = graph.search_provisions_trace(
            "50%_",
            mode="literal_text",
            top_k=10,
            jurisdiction="UA",
            as_of="2025-06-01",
        )
        assert [row.provision_id for row in literal.results] == ["p1"]
        assert literal.status == "complete"
        assert literal.limitations == ()

        unresolved = graph.search_provisions_trace(
            "Exception",
            mode="literal_text",
            top_k=10,
            jurisdiction="UA",
            as_of="2025-06-01",
        )
        assert unresolved.results == ()
        assert unresolved.candidate_total == 0
        assert unresolved.status == "limited"
        assert "unresolved_temporal_candidates_excluded" in unresolved.limitations

        pattern = graph.search_provisions_trace(
            "%50%_%",
            mode="explicit_pattern",
            top_k=10,
            jurisdiction="UA",
            as_of="2025-06-01",
        )
        assert {row.provision_id for row in pattern.results} == {"p1", "p2"}
        assert pattern.mode == "explicit_pattern"
        assert pattern.index_snapshot_id == exact.index_snapshot_id
        assert pattern.replay_key != literal.replay_key

        truncated = graph.search_provisions_trace(
            "p1",
            mode="exact_reference",
            top_k=0,
            jurisdiction="UA",
            as_of="2025-06-01",
            provision_type="article",
            legal_unit_subtype="budget",
        )
        assert truncated.candidate_total == 1
        assert truncated.returned_total == 0
        assert truncated.remaining_candidates == 1
        assert truncated.status == "limited"
        assert truncated.replay_key != exact.replay_key

        changed_date = graph.search_provisions_trace(
            "p1",
            mode="exact_reference",
            top_k=1,
            jurisdiction="UA",
            as_of="2026-06-01",
            provision_type="article",
            legal_unit_subtype="budget",
        )
        assert changed_date.candidate_total == 0
        assert changed_date.replay_key != exact.replay_key
    finally:
        graph.close()


def test_provision_search_replay_key_changes_when_source_snapshot_changes(tmp_path: Path) -> None:
    from polisyos.lex.knowledge.search import LegalKnowledgeGraph

    db_path = tmp_path / "provisions.duckdb"
    _seed_provision_search_db(db_path)
    first_graph = LegalKnowledgeGraph(db_path=db_path, index_dir=tmp_path / "no-index")
    first = first_graph.search_provisions_trace("p1", mode="exact_reference", top_k=1)
    first_graph.close()

    with duckdb.connect(str(db_path)) as con:
        con.execute(
            "UPDATE lex_provisions SET effective_from = '2024-01-02' WHERE provision_id = 'p1'"
        )

    second_graph = LegalKnowledgeGraph(db_path=db_path, index_dir=tmp_path / "no-index")
    try:
        second = second_graph.search_provisions_trace("p1", mode="exact_reference", top_k=1)
    finally:
        second_graph.close()

    assert first.results[0].provision_id == second.results[0].provision_id == "p1"
    assert first.index_snapshot_id != second.index_snapshot_id
    assert first.replay_key != second.replay_key


def test_provision_semantic_search_without_encoder_is_an_explicit_limitation(
    tmp_path: Path,
) -> None:
    from polisyos.lex.knowledge.search import LegalKnowledgeGraph

    db_path = tmp_path / "provisions.duckdb"
    _seed_provision_search_db(db_path)
    graph = LegalKnowledgeGraph(db_path=db_path, index_dir=tmp_path / "no-index")
    try:
        trace = graph.search_provisions_trace("budget reports", mode="semantic", top_k=5)
        assert trace.status == "unavailable"
        assert trace.results == ()
        assert trace.candidate_total is None
        assert trace.candidate_count_basis == "unknown"
        assert trace.snapshot_binding == "not_established"
        assert "query_encoder_assets_unavailable" in trace.limitations
    finally:
        graph.close()


def _amendment_query(
    *,
    knowledge_cutoff: bytes,
    admission_cutoff: bytes = b"2026-01-01T00:00:00Z",
) -> epoch_contract.LegalAmendmentWindowResolutionQuery:
    valid = b"2025-01-15"
    profiles = {
        "valid_effect": "epoch.coordinate.valid-date.v1",
        "visibility_knowledge_cutoff": "epoch.coordinate.knowledge-time.v1",
        "purpose_admission_cutoff": "epoch.coordinate.admission-time.v1",
    }
    return epoch_contract.LegalAmendmentWindowResolutionQuery(
        jurisdiction="UA",
        domain="fiscal",
        authority_purpose="publication",
        valid_effect_value=__import__("datetime").date.fromisoformat(valid.decode()),
        valid_effect_coordinate_schema_profile=profiles["valid_effect"],
        valid_effect_coordinate_ref=epoch_contract.native_coordinate_ref(
            family="lex_amendment_window",
            role="valid_effect",
            schema_profile=profiles["valid_effect"],
            coordinate_bytes=valid,
        ),
        visibility_knowledge_cutoff_schema_profile=(profiles["visibility_knowledge_cutoff"]),
        visibility_knowledge_cutoff_bytes=knowledge_cutoff,
        visibility_knowledge_cutoff_ref=epoch_contract.native_coordinate_ref(
            family="lex_amendment_window",
            role="visibility_knowledge_cutoff",
            schema_profile=profiles["visibility_knowledge_cutoff"],
            coordinate_bytes=knowledge_cutoff,
        ),
        purpose_admission_cutoff_schema_profile=profiles["purpose_admission_cutoff"],
        purpose_admission_cutoff_bytes=admission_cutoff,
        purpose_admission_cutoff_ref=epoch_contract.native_coordinate_ref(
            family="lex_amendment_window",
            role="purpose_admission_cutoff",
            schema_profile=profiles["purpose_admission_cutoff"],
            coordinate_bytes=admission_cutoff,
        ),
        requested_query_context_ref=(
            "sha256:1111111111111111111111111111111111111111111111111111111111111111"
        ),
    )


def test_legal_store_evidence_refs_ignore_physical_checkout_path(tmp_path) -> None:
    canonical_path = Path("production_data/lex/canonical/lex_knowledge_graph.duckdb")
    observed = []
    threshold_row = (
        "threshold-1",
        "fact-1",
        "tax_rate",
        "<=",
        0.2,
        "",
        "ratio",
        "firms",
        "doc-1",
        "family-1",
        "version-1",
        "body:1/item:1",
        "article 1",
        "UA",
        "fiscal",
        "obligation",
        "obligation",
        "2024-01-01",
        "",
        "resolved",
        "normative_fact",
    )
    for checkout_name in ("checkout-a", "checkout-b"):
        db_path = tmp_path / checkout_name / "lex_knowledge_graph.duckdb"
        db_path.parent.mkdir()
        with duckdb.connect(str(db_path)):
            pass
        store = LegalKnowledgeStore(
            db_path=db_path,
            index_dir=db_path.parent,
            canonical_db_ref_path=canonical_path,
        )
        try:
            threshold = store._to_rule_threshold_row(threshold_row)
            evaluation = store._threshold_evaluation(
                threshold,
                status="admitted",
                reason="threshold_satisfied",
            )
            observed.append((threshold.provision_ref, evaluation.threshold_ref))
        finally:
            store.close()

    expected_provision_ref = (
        "duckdb://production_data/lex/canonical/lex_knowledge_graph.duckdb"
        "#lex_provisions/doc-1:body:1/item:1"
    )
    expected_threshold_ref = (
        "duckdb://production_data/lex/canonical/lex_knowledge_graph.duckdb"
        "#lex_rule_thresholds/threshold-1"
    )
    assert observed == [
        (expected_provision_ref, expected_threshold_ref),
        (expected_provision_ref, expected_threshold_ref),
    ]


def test_legal_store_reads_explicit_candidates_and_refuses_legacy_trust_markers(
    tmp_path,
) -> None:
    db_path = tmp_path / "lex_knowledge_graph.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            CREATE TABLE lex_facts (
                fact_id VARCHAR,
                subject_id VARCHAR,
                subject_en VARCHAR,
                predicate VARCHAR,
                object_id VARCHAR,
                object_en VARCHAR,
                fact_text VARCHAR,
                confidence REAL,
                norm_type VARCHAR,
                action_canon VARCHAR,
                norm_type_canon VARCHAR,
                condition_text_uk VARCHAR,
                exception_text_uk VARCHAR,
                procedure_text_uk VARCHAR,
                thresholds_json VARCHAR,
                source_quote_uk VARCHAR,
                trust_tier VARCHAR,
                grounding_status VARCHAR,
                canonical_status VARCHAR,
                reference_resolution_status VARCHAR,
                structure_quality VARCHAR,
                constraint_type_canon VARCHAR,
                jurisdiction VARCHAR,
                top_domain VARCHAR,
                effective_from VARCHAR,
                effective_to VARCHAR,
                doc_name VARCHAR,
                doc_reestr_code VARCHAR,
                provision_citation VARCHAR
            )
            """
        )
        con.execute("CREATE TABLE lex_fact_grounded AS SELECT * FROM lex_facts WHERE 1 = 0")
        con.execute("CREATE TABLE lex_normative_facts AS SELECT * FROM lex_facts WHERE 1 = 0")
        con.execute("CREATE TABLE lex_fact_candidates AS SELECT * FROM lex_facts WHERE 1 = 0")
        con.execute(
            """
            CREATE TABLE lex_rule_thresholds (
                threshold_id VARCHAR,
                fact_id VARCHAR,
                metric VARCHAR
            )
            """
        )
        row = (
            "f1",
            "s1",
            "body",
            "requires",
            "o1",
            "permit",
            "Body requires permit",
            0.9,
            "obligation",
            "requires",
            "obligation",
            "",
            "",
            "",
            '[{"metric":"vat_rate"}]',
            "Орган зобов'язаний надати дозвіл.",
            "normative_fact",
            "exact_quote",
            "canonicalized",
            "resolved",
            "structured_legal_unit",
            "",
            "UA",
            "transport",
            "2024-01-01",
            "",
            "Mock law",
            "123",
            "стаття 1",
        )
        con.execute(
            "INSERT INTO lex_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )
        candidate_row = (*row[:16], "search_candidate", *row[17:])
        con.execute(
            "INSERT INTO lex_fact_candidates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            candidate_row,
        )
        con.execute(
            "INSERT INTO lex_fact_grounded VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )
        con.execute(
            "INSERT INTO lex_normative_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )
        con.execute("INSERT INTO lex_rule_thresholds VALUES ('t1', 'f1', 'vat_rate')")

    store = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path)
    try:
        facts = store.text_search_facts("permit", domain="transport", trust_tier="search_candidate")
        assert len(facts) == 1
        assert facts[0].fact_id == "f1"
        assert facts[0].trust_tier == "search_candidate"

        with pytest.raises(LegalSourceRelationVerificationMissingError):
            store.text_search_facts("permit", domain="transport")
        with pytest.raises(LegalSourceRelationVerificationMissingError):
            store.text_search_facts("permit", domain="transport", trust_tier="normative_fact")
        with pytest.raises(LegalSourceRelationVerificationMissingError):
            store.find_constraints(domain="transport", jurisdiction="UA")
        with pytest.raises(LegalSourceRelationVerificationMissingError):
            store.search_facts_with_threshold("vat_rate", domain="transport")
        with pytest.raises(LegalSourceRelationVerificationMissingError):
            store.get_applicable_norms(domain="transport", jurisdiction="UA", as_of="2024-02-01")
    finally:
        store.close()


def test_missing_native_table_is_blocked_not_empty(tmp_path: Path) -> None:
    db_path = tmp_path / "missing-owner-tables.duckdb"
    with duckdb.connect(str(db_path)):
        pass
    owner = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path)
    artifacts = FileSystemCAS(tmp_path / "cas")
    adapter = semantic_epoch.LexEpochBoundaryOwnerAdapter(
        owner=owner,
        artifacts=artifacts,
    )
    registration = semantic_epoch.EpochBoundarySourceRegistration(
        registration_id="all-amendments",
        owner_kind="lex_amendment_window",
        owner_source_ref=(
            "sha256:2222222222222222222222222222222222222222222222222222222222222222"
        ),
        opaque_scope_binding_ref=(
            "sha256:3333333333333333333333333333333333333333333333333333333333333333"
        ),
    )
    try:
        batch = adapter.resolve_complete_batch(
            registration=registration,
            owner_query=_amendment_query(knowledge_cutoff=b"2025-03-01T00:00:00Z"),
        )
    finally:
        owner.close()

    assert batch.status == "unresolved"
    assert batch.declared_member_count == 0
    assert batch.assessments == ()
    assert batch.failure_codes == ("amendment_owner_table_not_established",)
    assert batch.owner_source_snapshot_ref is not None


def test_retroactive_row_differs_before_and_after_knowledge_cutoff(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "retroactive-amendment.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            CREATE TABLE lex_amendments (
                amendment_id VARCHAR,
                amended_doc_id VARCHAR,
                target_anchor VARCHAR,
                effective_from TIMESTAMP,
                created_at TIMESTAMP
            )
            """
        )
        con.execute(
            """
            CREATE TABLE lex_facts (
                doc_id VARCHAR,
                jurisdiction VARCHAR,
                top_domain VARCHAR
            )
            """
        )
        con.execute(
            "INSERT INTO lex_amendments VALUES "
            "('a-1', 'doc-1', 'article-1', '2025-01-01', '2025-02-01')"
        )
        con.execute("INSERT INTO lex_facts VALUES ('doc-1', 'UA', 'fiscal')")
    store = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path)
    try:
        before_query = _amendment_query(knowledge_cutoff=b"2025-01-31T23:59:59Z")
        before = store.resolve_amendment_window_denominator(query=before_query)
        after_query = _amendment_query(knowledge_cutoff=b"2025-02-02T00:00:00Z")
        after = store.resolve_amendment_window_denominator(query=after_query)
        after_snapshot = store.load_amendment_owner_snapshot(ref=after.owner_source_snapshot_ref)
        semantic_epoch._verify_lex_snapshot(
            owner=store,
            payload=after_snapshot,
            receipt=after,
            expected_query=after_query,
        )
    finally:
        store.close()

    assert before.owner_source_snapshot_ref == after.owner_source_snapshot_ref
    assert before.declared_amendment_count == after.declared_amendment_count == 1
    # The real owner DDL uses timezone-naive TIMESTAMP. The query coordinates
    # carry Z, but the source schema declares no zone, so neither cutoff may
    # promote this row by assigning the host zone or UTC after the fact.
    assert before.status == after.status == "unresolved"
    assert before.failure_codes == after.failure_codes == ("amendment_knowledge_cutoff_unresolved",)
    assert before.assessments[0].disposition == after.assessments[0].disposition == "unresolved"
    assert before.denominator_hash != after.denominator_hash


@pytest.mark.parametrize(
    ("successor_start", "known_dispositions", "known_end"),
    [
        ("2025-01-10", ["not_applicable", "applicable"], date(2025, 1, 10)),
        ("2025-01-01", ["unresolved", "unresolved"], None),
    ],
)
def test_amendment_successor_only_closes_predecessor_once_visible_at_both_cutoffs(
    tmp_path: Path,
    successor_start: str,
    known_dispositions: list[str],
    known_end: date | None,
) -> None:
    db_path = tmp_path / "late-amendment-successor.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            CREATE TABLE lex_amendments (
                amendment_id VARCHAR,
                amended_doc_id VARCHAR,
                target_anchor VARCHAR,
                effective_from DATE,
                created_at TIMESTAMPTZ
            )
            """
        )
        con.execute(
            "CREATE TABLE lex_facts (doc_id VARCHAR, jurisdiction VARCHAR, top_domain VARCHAR)"
        )
        con.execute(
            "INSERT INTO lex_amendments VALUES "
            "('a-1', 'doc-1', 'article-1', '2025-01-01', '2025-01-02T00:00:00Z')"
        )
        con.execute("INSERT INTO lex_facts VALUES ('doc-1', 'UA', 'fiscal')")

    before = b"2025-01-20T00:00:00Z"
    after = b"2025-02-01T00:00:00Z"
    original_query = _amendment_query(knowledge_cutoff=before, admission_cutoff=before)
    store = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path)
    try:
        original = store.resolve_amendment_window_denominator(query=original_query)
        original_snapshot = store.load_amendment_owner_snapshot(
            ref=original.owner_source_snapshot_ref
        )
    finally:
        store.close()

    assert original.declared_amendment_count == 1
    assert original.assessments[0].disposition == "applicable"
    assert original.assessments[0].effective_to is None

    with duckdb.connect(str(db_path)) as con:
        con.execute(
            "INSERT INTO lex_amendments VALUES "
            "('b-1', 'doc-1', 'article-1', ?, '2025-02-01T00:00:00Z')",
            [successor_start],
        )

    store = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path)
    try:
        semantic_epoch._verify_lex_snapshot(
            owner=store, payload=original_snapshot, receipt=original, expected_query=original_query
        )
        hidden_cutoffs = ((before, before), (before, after), (after, before))
        for knowledge_cutoff, admission_cutoff in hidden_cutoffs:
            query = _amendment_query(
                knowledge_cutoff=knowledge_cutoff, admission_cutoff=admission_cutoff
            )
            receipt = store.resolve_amendment_window_denominator(query=query)
            assert receipt.declared_amendment_count == 2
            assert [row.disposition for row in receipt.assessments] == [
                "applicable",
                "not_applicable",
            ]
            assert receipt.assessments[0] == original.assessments[0]
            snapshot = store.load_amendment_owner_snapshot(ref=receipt.owner_source_snapshot_ref)
            semantic_epoch._verify_lex_snapshot(
                owner=store, payload=snapshot, receipt=receipt, expected_query=query
            )

        query = _amendment_query(knowledge_cutoff=after, admission_cutoff=after)
        receipt = store.resolve_amendment_window_denominator(query=query)
        assert [row.disposition for row in receipt.assessments] == known_dispositions
        assert receipt.assessments[0].effective_to == known_end
        snapshot = store.load_amendment_owner_snapshot(ref=receipt.owner_source_snapshot_ref)
        assert all(row["effective_to"] is None for row in json.loads(snapshot)["rows"])
        artifacts = FileSystemCAS(tmp_path / "cas")
        adapter = semantic_epoch.LexEpochBoundaryOwnerAdapter(owner=store, artifacts=artifacts)
        batch = adapter.resolve_complete_batch(
            registration=semantic_epoch.EpochBoundarySourceRegistration(
                registration_id="late-amendment-successor",
                owner_kind="lex_amendment_window",
                owner_source_ref="sha256:" + "2" * 64,
                opaque_scope_binding_ref="sha256:" + "3" * 64,
            ),
            owner_query=query,
        )
        assert [row.disposition for row in batch.assessments] == known_dispositions
        _, persisted = semantic_epoch._load_owner_projection_mapping(
            artifacts, batch.denominator_receipt_ref
        )
        assert (
            epoch_contract.LegalAmendmentWindowDenominatorReceipt.model_validate(persisted)
            == receipt
        )
    finally:
        store.close()


def test_issued_lex_v1_replays_and_refuses_current_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Snapshot rows and hashes captured from the v1 DuckDB producer.
    legacy_rule: Final = "polisyos.lex.amendment-window-decision.v1"
    snapshot_hash = "sha256:fc517b56197dac8644cc03f8b222a72a16595bd5ac6512198880e40cb92293e0"
    rows = [
        {
            "amendment_id": "a-1",
            "amended_doc_id": "doc-1",
            "target_anchor": "article-1",
            "effective_from": "2025-01-01",
            "effective_to": "2025-01-10",
            "created_at": "2025-01-02T02:00:00+02:00",
            "scope_values": [["UA", "fiscal"]],
        },
        {
            "amendment_id": "b-1",
            "amended_doc_id": "doc-1",
            "target_anchor": "article-1",
            "effective_from": "2025-01-10",
            "effective_to": None,
            "created_at": "2025-02-01T02:00:00+02:00",
            "scope_values": [["UA", "fiscal"]],
        },
    ]
    snapshot = epoch_contract.canonical_epoch_bytes({"owner_failure_code": None, "rows": rows})
    cutoff = b"2025-01-20T00:00:00Z"
    query = _amendment_query(knowledge_cutoff=cutoff, admission_cutoff=cutoff)
    document_ref = ArtifactRef(
        artifact_id=epoch_contract.ArtifactID.model_validate(
            semantic_epoch._raw_cas_hash(b"doc-1")
        ),
        kind="lex.document",
        media_type="text/plain",
    )
    scope_ref = semantic_epoch._raw_cas_hash(
        epoch_contract.canonical_epoch_bytes({"jurisdiction": "UA", "domain": "fiscal"})
    )
    row_payloads = tuple(epoch_contract.canonical_epoch_bytes(row) for row in rows)
    assessments = tuple(
        epoch_contract.LegalAmendmentWindowAssessment(
            amendment_ref=ArtifactRef(
                artifact_id=epoch_contract.ArtifactID.model_validate(digest),
                kind="lex.amendment",
                media_type="application/json",
            ),
            amendment_content_hash=digest,
            amended_doc_ref=document_ref,
            resolved_scope_ref=scope_ref,
            effective_from=effective_from,
            effective_to=effective_to,
            disposition="not_applicable",
            failure_code=None,
        )
        for (effective_from, effective_to), digest in zip(
            ((date(2025, 1, 1), date(2025, 1, 10)), (date(2025, 1, 10), None)),
            map(semantic_epoch._raw_cas_hash, row_payloads),
            strict=True,
        )
    )
    receipt = epoch_contract.LegalAmendmentWindowDenominatorReceipt(
        query=query,
        owner_source_snapshot_ref=ArtifactRef(
            artifact_id=epoch_contract.ArtifactID.model_validate(snapshot_hash),
            kind="lex.amendment_owner_snapshot",
            media_type="application/json",
        ),
        owner_source_snapshot_content_hash=snapshot_hash,
        declared_amendment_count=2,
        assessments=assessments,
        denominator_hash="sha256:dc3882da1f4eb515ca17f2982354c267bf9c5d0abb69bb2ff6d8d41f76832cfc",
        status="resolved",
        failure_codes=(),
        applicability_rule_version=legacy_rule,
        predicate_class="recomputed",
    )
    replay_store = FileSystemCAS(tmp_path / "replay-cas")
    semantic_epoch._persist_owner_artifact_bytes(
        artifacts=replay_store,
        ref=receipt.owner_source_snapshot_ref,
        payload=snapshot,
        expected_kind="lex.amendment_owner_snapshot",
    )
    for row, payload in zip(assessments, row_payloads, strict=True):
        semantic_epoch._persist_owner_artifact_bytes(
            artifacts=replay_store,
            ref=row.amendment_ref,
            payload=payload,
            expected_kind="lex.amendment",
        )
    receipt_ref, _ = semantic_epoch._persist_model(
        store=replay_store,
        value=receipt,
        kind="epoch.lex_amendment_window_denominator",
        return_selected_profile=True,
    )
    assert semantic_epoch._resolve_selected_reference_graph(replay_store, receipt_ref) is not None

    db_path = tmp_path / "archived-owner.duckdb"
    with duckdb.connect(str(db_path)):
        pass
    store = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path)
    try:
        semantic_epoch._verify_lex_snapshot(
            owner=store, payload=snapshot, receipt=receipt, expected_query=query
        )

        current_rule = epoch_contract.LEX_AMENDMENT_WINDOW_RULE_VERSION
        version_only_rehash = epoch_contract.epoch_semantic_content_hash(
            domain=epoch_contract.LEX_AMENDMENT_WINDOW_DENOMINATOR_DOMAIN,
            value={
                "query": query.model_dump(mode="json"),
                "snapshot_hash": snapshot_hash,
                "assessments": [row.model_dump(mode="json") for row in assessments],
                "applicability_rule_version": current_rule,
            },
        )
        relabeled = epoch_contract.LegalAmendmentWindowDenominatorReceipt.model_validate(
            {
                **receipt.model_dump(mode="python"),
                "applicability_rule_version": current_rule,
                "denominator_hash": version_only_rehash,
            }
        )
        with pytest.raises(ValueError, match="cannot carry a materialized amendment end"):
            semantic_epoch._verify_lex_snapshot(
                owner=store, payload=snapshot, receipt=relabeled, expected_query=query
            )
        relabeled_ref, _ = semantic_epoch._persist_model(
            store=replay_store,
            value=relabeled,
            kind="epoch.lex_amendment_window_denominator",
            return_selected_profile=True,
        )
        assert semantic_epoch._resolve_selected_reference_graph(replay_store, relabeled_ref) is None

        monkeypatch.setattr(store, "resolve_amendment_window_denominator", lambda *, query: receipt)
        monkeypatch.setattr(store, "load_amendment_owner_snapshot", lambda *, ref: snapshot)
        artifacts = FileSystemCAS(tmp_path / "cas")
        adapter = semantic_epoch.LexEpochBoundaryOwnerAdapter(owner=store, artifacts=artifacts)
        registration = semantic_epoch.EpochBoundarySourceRegistration(
            registration_id="issued-lex-v1",
            owner_kind="lex_amendment_window",
            owner_source_ref="sha256:" + "2" * 64,
            opaque_scope_binding_ref="sha256:" + "3" * 64,
        )
        with pytest.raises(ValueError, match="current admission requires the current"):
            adapter.resolve_complete_batch(registration=registration, owner_query=query)
        assert not artifacts.has(receipt.owner_source_snapshot_ref.artifact_id)
    finally:
        store.close()


def test_lex_replay_normalizes_explicit_offsets_and_rejects_naive_instants() -> None:
    """Offset-aware source/query instants compare in UTC; absent zones stay unknown."""
    source_row: dict[str, object] = {
        "amendment_id": "offset-edition",
        "amended_doc_id": "doc-offset",
        "target_anchor": "article-offset",
        "effective_from": "2025-01-01",
        "effective_to": None,
        "created_at": "2025-02-01T23:00:00+02:00",
        "scope_values": [["UA", "fiscal"]],
    }

    def disposition(cutoff: bytes, row: dict[str, object] = source_row) -> Any:
        assessments = epoch_contract.recompute_legal_amendment_window_assessments(
            source_rows=[row],
            query=_amendment_query(knowledge_cutoff=cutoff),
            applicability_rule_version=epoch_contract.LEX_AMENDMENT_WINDOW_RULE_VERSION,
        )
        return assessments[0]

    before = disposition(b"2025-02-01T22:30:00+02:00")  # 20:30Z, before creation.
    after = disposition(b"2025-02-02T00:30:00+02:00")  # 22:30Z, after creation.
    equal_offset = disposition(b"2025-02-01T23:00:00+02:00")
    equal_z = disposition(b"2025-02-01T21:00:00Z")
    assert before.disposition == "not_applicable"
    assert after.disposition == "applicable"
    assert equal_offset.disposition == "applicable"
    assert equal_z == equal_offset
    for key in ("amended_doc_id", "target_anchor"):
        unidentified = disposition(b"2025-02-01T21:00:00Z", {**source_row, key: "  "})
        assert unidentified.disposition == "unresolved"
        assert unidentified.failure_code == "amendment_valid_effect_window_unresolved"

    padded = dict(
        source_row,
        amendment_id="different-doc",
        amended_doc_id=" doc-offset",
        effective_from="2025-01-10",
        scope_values=[],
    )
    exact, unknown = epoch_contract.recompute_legal_amendment_window_assessments(
        source_rows=[source_row, padded],
        query=_amendment_query(knowledge_cutoff=b"2025-02-01T21:00:00Z"),
        applicability_rule_version=epoch_contract.LEX_AMENDMENT_WINDOW_RULE_VERSION,
    )
    assert exact == equal_z
    assert unknown.disposition == "unresolved"

    # This would look visible if 01:00 naive were compared with 02:00 after
    # stripping the query's +02:00 offset. The source zone is undeclared.
    naive_source = dict(source_row, created_at="2025-02-01T01:00:00")
    naive_source_result = disposition(b"2025-02-01T02:00:00+02:00", naive_source)
    naive_query_result = disposition(b"2025-02-02T00:30:00", source_row)
    assert naive_source_result.disposition == naive_query_result.disposition == "unresolved"
    assert (
        naive_source_result.failure_code
        == naive_query_result.failure_code
        == ("amendment_knowledge_cutoff_unresolved")
    )
    uncertain_successor = dict(
        naive_source, amendment_id="unknown-clock", effective_from="2025-01-10"
    )
    mixed = epoch_contract.recompute_legal_amendment_window_assessments(
        source_rows=[source_row, uncertain_successor],
        query=_amendment_query(knowledge_cutoff=b"2025-02-02T00:30:00+02:00"),
        applicability_rule_version=epoch_contract.LEX_AMENDMENT_WINDOW_RULE_VERSION,
    )
    assert [(row.disposition, row.failure_code) for row in mixed] == [
        ("unresolved", "amendment_knowledge_cutoff_unresolved"),
        ("unresolved", "amendment_knowledge_cutoff_unresolved"),
    ]


def test_missing_amendment_effective_window_stays_in_complete_denominator(
    tmp_path: Path,
) -> None:
    """An owner row without a valid/effect coordinate is unresolved, not omitted."""

    db_path = tmp_path / "missing-amendment-window.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            CREATE TABLE lex_amendments (
                amendment_id VARCHAR,
                amended_doc_id VARCHAR,
                target_anchor VARCHAR,
                effective_from VARCHAR,
                created_at TIMESTAMP
            )
            """
        )
        con.execute(
            """
            CREATE TABLE lex_facts (
                doc_id VARCHAR,
                jurisdiction VARCHAR,
                top_domain VARCHAR
            )
            """
        )
        con.execute(
            "INSERT INTO lex_amendments VALUES "
            "('a-missing-window', 'doc-1', 'article-1', '', '2025-02-01')"
        )
        con.execute("INSERT INTO lex_facts VALUES ('doc-1', 'UA', 'fiscal')")
    store = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path)
    try:
        query = _amendment_query(knowledge_cutoff=b"2025-02-02T00:00:00Z")
        receipt = store.resolve_amendment_window_denominator(query=query)
        snapshot = store.load_amendment_owner_snapshot(ref=receipt.owner_source_snapshot_ref)
        semantic_epoch._verify_lex_snapshot(
            owner=store, payload=snapshot, receipt=receipt, expected_query=query
        )
    finally:
        store.close()

    assert receipt.declared_amendment_count == len(receipt.assessments) == 1
    assert receipt.status == "unresolved"
    assert receipt.failure_codes == ("amendment_valid_effect_window_unresolved",)
    assert receipt.assessments[0].effective_from is None
    assert receipt.assessments[0].effective_to is None
    assert receipt.assessments[0].failure_code == ("amendment_valid_effect_window_unresolved")
    assert b'"effective_from":""' in snapshot


@pytest.mark.parametrize(
    "invalid_start",
    ["2025-W02-1", "2025-01-10junk", "2025-01-10T00:00:00Z", "2025-02-29"],
)
def test_unresolved_lex_window_partition_is_typed_and_verified(
    tmp_path: Path, invalid_start: str
) -> None:
    db_path = tmp_path / "inverted-amendment-window.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            CREATE TABLE lex_amendments (
                amendment_id VARCHAR,
                amended_doc_id VARCHAR,
                target_anchor VARCHAR,
                effective_from VARCHAR,
                created_at VARCHAR
            )
            """
        )
        con.execute(
            """
            CREATE TABLE lex_facts (
                doc_id VARCHAR,
                jurisdiction VARCHAR,
                top_domain VARCHAR
            )
            """
        )
        con.execute(
            "INSERT INTO lex_amendments VALUES "
            "('a-inverted', 'doc-1', 'article-1', '2025-12-01', '2025-02-01T00:00:00Z'), "
            "('b-invalid-date', 'doc-1', 'article-1', ?, '2025-02-01T00:00:00Z'), "
            "('c-missing-window', 'doc-2', 'article-2', '', 'not-a-time'), "
            "('d-bad-created', 'doc-3', 'article-3', '2025-01-01', 'not-a-time'), "
            "('e-calendar-before', 'doc-4', 'article-4', '2025-01-01', '2025-02-01T00:00:00Z'), "
            "('f-calendar-after', 'doc-4', 'article-4', '2025-06-01', '2025-02-01T00:00:00Z'), "
            "('g-duplicate-start-a', 'doc-5', 'article-5', '2025-01-01', '2025-02-01T00:00:00Z'), "
            "('h-duplicate-start-b', 'doc-5', 'article-5', '2025-01-01', '2025-02-01T00:00:00Z')",
            [invalid_start],
        )
        con.execute(
            "INSERT INTO lex_facts VALUES "
            "('doc-1', 'UA', 'fiscal'), ('doc-2', 'UA', 'fiscal'), "
            "('doc-3', 'UA', 'fiscal'), ('doc-4', 'UA', 'fiscal'), "
            "('doc-5', 'UA', 'fiscal')"
        )

    store = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path)
    try:
        query = _amendment_query(knowledge_cutoff=b"2025-02-02T00:00:00Z")
        receipt = store.resolve_amendment_window_denominator(query=query)
        snapshot = store.load_amendment_owner_snapshot(ref=receipt.owner_source_snapshot_ref)
        semantic_epoch._verify_lex_snapshot(
            owner=store, payload=snapshot, receipt=receipt, expected_query=query
        )
        assert json.loads(snapshot)["rows"][1]["effective_from"] == invalid_start
        batch = semantic_epoch.LexEpochBoundaryOwnerAdapter(
            owner=store, artifacts=FileSystemCAS(tmp_path / "cas")
        ).resolve_complete_batch(
            registration=semantic_epoch.EpochBoundarySourceRegistration(
                registration_id="invalid-amendment-start",
                owner_kind="lex_amendment_window",
                owner_source_ref="sha256:" + "2" * 64,
                opaque_scope_binding_ref="sha256:" + "3" * 64,
            ),
            owner_query=query,
        )
        reopened = FileSystemCAS(tmp_path / "cas")
        selected, persisted = semantic_epoch._load_owner_projection_mapping(
            reopened, batch.denominator_receipt_ref
        )
        assert semantic_epoch._resolve_selected_reference_graph(reopened, selected) is not None
        assert (
            epoch_contract.LegalAmendmentWindowDenominatorReceipt.model_validate(persisted)
            == receipt
        )
        invalid_time_query = _amendment_query(
            knowledge_cutoff=b"not-a-cutoff",
            admission_cutoff=b"not-an-admission-cutoff",
        )
        invalid_time_receipt = store.resolve_amendment_window_denominator(query=invalid_time_query)
        semantic_epoch._verify_lex_snapshot(
            owner=store,
            payload=snapshot,
            receipt=invalid_time_receipt,
            expected_query=invalid_time_query,
        )
    finally:
        store.close()

    assert receipt.declared_amendment_count == len(receipt.assessments) == 8
    assert receipt.status == "unresolved"
    assert receipt.failure_codes == (
        "amendment_knowledge_cutoff_unresolved",
        "amendment_valid_effect_window_unresolved",
    )
    inverted = receipt.assessments[0]
    assert inverted.effective_from is None
    assert inverted.effective_to is None
    assert inverted.failure_code == "amendment_valid_effect_window_unresolved"
    assert inverted.disposition == "unresolved"
    # A visible chain with a non-calendar date cannot support either member.
    successor = receipt.assessments[1]
    assert successor.effective_from is None
    assert successor.effective_to is None
    assert successor.failure_code == "amendment_valid_effect_window_unresolved"
    assert successor.disposition == "unresolved"
    assert receipt.assessments[2].failure_code == "amendment_valid_effect_window_unresolved"
    assert receipt.assessments[3].failure_code == "amendment_knowledge_cutoff_unresolved"
    assert receipt.assessments[4].disposition == "applicable"
    assert receipt.assessments[4].effective_to == date(2025, 6, 1)
    assert receipt.assessments[4].failure_code is None
    assert receipt.assessments[5].disposition == "not_applicable"
    assert receipt.assessments[6].effective_from is None
    assert receipt.assessments[6].effective_to is None
    assert receipt.assessments[6].failure_code == "amendment_valid_effect_window_unresolved"
    assert receipt.assessments[7].effective_from is None
    assert receipt.assessments[7].effective_to is None
    assert receipt.assessments[7].failure_code == "amendment_valid_effect_window_unresolved"
    assert all(receipt.assessments[index].disposition == "unresolved" for index in (0, 1, 2, 6, 7))
    assert invalid_time_receipt.owner_source_snapshot_ref == receipt.owner_source_snapshot_ref
    assert invalid_time_receipt.assessments[0].failure_code == (
        "amendment_valid_effect_window_unresolved"
    )
    assert invalid_time_receipt.assessments[1].failure_code == (
        "amendment_valid_effect_window_unresolved"
    )
    assert invalid_time_receipt.assessments[2].failure_code == (
        "amendment_valid_effect_window_unresolved"
    )
    assert invalid_time_receipt.assessments[3].failure_code == (
        "amendment_knowledge_cutoff_unresolved"
    )
    assert all(
        invalid_time_receipt.assessments[index].failure_code
        == "amendment_valid_effect_window_unresolved"
        for index in (6, 7)
    )

    forged_assessment = inverted.model_copy(
        update={
            "effective_from": date(2025, 12, 1),
            "effective_to": date(2025, 12, 31),
            "disposition": "not_applicable",
            "failure_code": None,
        }
    )
    forged_assessments = (forged_assessment, *receipt.assessments[1:])
    forged_failure_codes = tuple(
        sorted(
            {
                *(
                    assessment.failure_code
                    for assessment in forged_assessments
                    if assessment.failure_code
                ),
                *((receipt.owner_failure_code,) if receipt.owner_failure_code else ()),
            }
        )
    )
    forged_denominator = epoch_contract.epoch_semantic_content_hash(
        domain=epoch_contract.LEX_AMENDMENT_WINDOW_DENOMINATOR_DOMAIN,
        value={
            "query": receipt.query.model_dump(mode="json"),
            "snapshot_hash": receipt.owner_source_snapshot_content_hash,
            "applicability_rule_version": receipt.applicability_rule_version,
            "assessments": [
                assessment.model_dump(mode="json") for assessment in forged_assessments
            ],
        },
    )
    forged_receipt = epoch_contract.LegalAmendmentWindowDenominatorReceipt.model_validate(
        {
            **receipt.model_dump(mode="python"),
            "assessments": forged_assessments,
            "failure_codes": forged_failure_codes,
            "status": "unresolved" if forged_failure_codes else "resolved",
            "denominator_hash": forged_denominator,
        }
    )
    assert forged_receipt.denominator_hash != receipt.denominator_hash
    with pytest.raises(ValueError, match="Lex disposition differs from recomputed source decision"):
        semantic_epoch._verify_lex_snapshot(
            owner=store,
            payload=snapshot,
            receipt=forged_receipt,
            expected_query=query,
        )


def test_legal_knowledge_store_refuses_legacy_quality_markers_without_relation_verifier(
    tmp_path,
) -> None:
    db_path = tmp_path / "lex_quality_graph.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            CREATE TABLE lex_normative_facts (
                fact_id VARCHAR,
                subject_en VARCHAR,
                predicate VARCHAR,
                object_en VARCHAR,
                fact_text VARCHAR,
                confidence REAL,
                norm_type VARCHAR,
                action_canon VARCHAR,
                norm_type_canon VARCHAR,
                thresholds_json VARCHAR,
                source_quote_uk VARCHAR,
                trust_tier VARCHAR,
                grounding_status VARCHAR,
                canonical_status VARCHAR,
                reference_resolution_status VARCHAR,
                structure_quality VARCHAR,
                constraint_type_canon VARCHAR,
                jurisdiction VARCHAR,
                top_domain VARCHAR,
                effective_from VARCHAR,
                effective_to VARCHAR,
                doc_name VARCHAR,
                doc_reestr_code VARCHAR,
                provision_citation VARCHAR,
                fused_confidence REAL,
                quality_band VARCHAR
            )
            """
        )
        con.execute(
            "CREATE TABLE lex_high_confidence_norms AS SELECT * FROM lex_normative_facts WHERE 1 = 0"
        )
        con.execute(
            """
            CREATE TABLE lex_rule_thresholds (
                threshold_id VARCHAR,
                fact_id VARCHAR,
                metric VARCHAR
            )
            """
        )
        con.execute(
            """
            INSERT INTO lex_normative_facts VALUES
            ('low1', 'body', 'requires', 'permit', 'Low confidence permit rule', 0.80, 'obligation', 'requires',
             'obligation', '[{"metric":"permit_rate"}]', 'quote', 'normative_fact', 'exact_quote', 'canonicalized',
             'resolved', 'structured_legal_unit', '', 'UA', 'transport', '2024-01-01', '', 'Low law', 'L-1',
             'стаття 1', 0.42, 'grounded')
            """
        )
        con.execute(
            """
            INSERT INTO lex_high_confidence_norms VALUES
            ('high1', 'body', 'requires', 'permit', 'High confidence permit rule', 0.95, 'obligation', 'requires',
             'obligation', '[{"metric":"permit_rate"}]', 'quote', 'normative_fact', 'exact_quote', 'canonicalized',
             'resolved', 'structured_legal_unit', '', 'UA', 'transport', '2024-01-01', '', 'High law', 'H-1',
             'стаття 2', 0.91, 'high_confidence_norm')
            """
        )
        con.execute("INSERT INTO lex_rule_thresholds VALUES ('t-low', 'low1', 'permit_rate')")
        con.execute("INSERT INTO lex_rule_thresholds VALUES ('t-high', 'high1', 'permit_rate')")

    store = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path)
    try:
        with pytest.raises(LegalSourceRelationVerificationMissingError):
            store.find_constraints(
                domain="transport",
                jurisdiction="UA",
                min_fused_confidence=0.85,
                quality_band="high_confidence_norm",
            )

        with pytest.raises(LegalSourceRelationVerificationMissingError):
            store.search_facts_with_threshold(
                "permit_rate",
                domain="transport",
                min_fused_confidence=0.85,
                quality_band="high_confidence_norm",
            )
    finally:
        store.close()


def test_legal_candidate_search_keeps_resolved_time_filter_and_refuses_norm_projection(
    tmp_path,
) -> None:
    db_path = tmp_path / "lex_temporal_graph.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            CREATE TABLE lex_facts (
                fact_id VARCHAR,
                subject_en VARCHAR,
                predicate VARCHAR,
                object_en VARCHAR,
                fact_text VARCHAR,
                confidence REAL,
                norm_type VARCHAR,
                action_canon VARCHAR,
                norm_type_canon VARCHAR,
                thresholds_json VARCHAR,
                source_quote_uk VARCHAR,
                trust_tier VARCHAR,
                grounding_status VARCHAR,
                canonical_status VARCHAR,
                reference_resolution_status VARCHAR,
                structure_quality VARCHAR,
                constraint_type_canon VARCHAR,
                jurisdiction VARCHAR,
                top_domain VARCHAR,
                effective_from VARCHAR,
                effective_to VARCHAR,
                temporal_state VARCHAR,
                temporal_resolution_status VARCHAR,
                temporal_source_scope VARCHAR,
                temporal_source_kind VARCHAR,
                temporal_confidence REAL,
                temporal_provenance_json VARCHAR,
                doc_name VARCHAR,
                doc_reestr_code VARCHAR,
                provision_anchor VARCHAR,
                provision_citation VARCHAR
            )
            """
        )
        con.execute(
            """
            INSERT INTO lex_facts VALUES
            ('resolved1', 'body', 'requires', 'permit', 'Resolved rule', 0.9, 'obligation', 'requires',
             'obligation', '[]', 'quote', 'search_candidate', 'exact_quote', 'canonicalized', 'resolved',
             'structured_legal_unit', '', 'UA', 'transport', '2024-01-01', '', 'current', 'resolved',
             'document', 'doc_temporal_inheritance', 0.9, '{}', 'Resolved law', 'R-1', 'art:1', 'стаття 1'),
            ('unknown1', 'body', 'requires', 'permit', 'Unknown temporal rule', 0.9, 'obligation', 'requires',
             'obligation', '[]', 'quote', 'search_candidate', 'exact_quote', 'canonicalized', 'resolved',
             'structured_legal_unit', '', 'UA', 'transport', '', '', 'current', 'unknown',
             'document', 'status_semantics', 0.5, '{}', 'Unknown law', 'U-1', 'art:2', 'стаття 2')
            """
        )
        con.execute(
            "CREATE TABLE lex_rule_thresholds (threshold_id VARCHAR, fact_id VARCHAR, metric VARCHAR)"
        )

    store = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path)
    try:
        candidates = store.text_search_facts(
            "permit",
            domain="transport",
            jurisdiction="UA",
            trust_tier="search_candidate",
            as_of="2024-02-01",
        )
        assert [fact.fact_id for fact in candidates] == ["resolved1"]
        assert candidates[0].temporal_resolution_status == "resolved"
        with pytest.raises(LegalSourceRelationVerificationMissingError):
            store.get_applicable_norms(domain="transport", jurisdiction="UA", as_of="2024-02-01")
    finally:
        store.close()


def test_lex_owner_rows_are_selected_and_document_ids_are_not_content(tmp_path: Path) -> None:
    db_path = tmp_path / "lex-owner-rows.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            "CREATE TABLE lex_amendments (amendment_id VARCHAR, amended_doc_id VARCHAR, target_anchor VARCHAR, effective_from TIMESTAMP, created_at TIMESTAMP)"
        )
        con.execute(
            "CREATE TABLE lex_facts (doc_id VARCHAR, jurisdiction VARCHAR, top_domain VARCHAR)"
        )
        con.execute(
            "INSERT INTO lex_amendments VALUES ('a-1', 'doc-1', 'article-1', '2025-01-01', '2025-02-01')"
        )
        con.execute("INSERT INTO lex_facts VALUES ('doc-1', 'UA', 'fiscal')")
    owner = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path)
    artifacts = FileSystemCAS(tmp_path / "cas")
    adapter = semantic_epoch.LexEpochBoundaryOwnerAdapter(owner=owner, artifacts=artifacts)
    registration = semantic_epoch.EpochBoundarySourceRegistration(
        registration_id="all-lex-rows",
        owner_kind="lex_amendment_window",
        owner_source_ref="sha256:" + "2" * 64,
        opaque_scope_binding_ref="sha256:" + "3" * 64,
    )
    try:
        owner_query = _amendment_query(knowledge_cutoff=b"2025-02-02T00:00:00Z")
        receipt = owner.resolve_amendment_window_denominator(query=owner_query)
        batch = adapter.resolve_complete_batch(registration=registration, owner_query=owner_query)
        persisted_receipt_ref, persisted_receipt_payload = (
            semantic_epoch._load_owner_projection_mapping(artifacts, batch.denominator_receipt_ref)
        )
        persisted_receipt = epoch_contract.LegalAmendmentWindowDenominatorReceipt.model_validate(
            persisted_receipt_payload
        )
        assert persisted_receipt_ref.kind == "epoch.lex_amendment_window_denominator"
        assert persisted_receipt.applicability_rule_version == (
            epoch_contract.LEX_AMENDMENT_WINDOW_RULE_VERSION
        )
        assert persisted_receipt.predicate_class == "recomputed"
        assert batch.predicate_class == "independently_reconciled"
        snapshot_ref, snapshot = semantic_epoch._load_owner_projection_mapping(
            artifacts, receipt.owner_source_snapshot_ref
        )
        row_ref, row = semantic_epoch._load_owner_projection_mapping(
            artifacts, receipt.assessments[0].amendment_ref
        )
        doc_ref = receipt.assessments[0].amended_doc_ref
        assert snapshot_ref.manifest_profile_sha256 is not None
        assert artifacts.get_manifest(snapshot_ref).canon == epoch_contract.epoch_canon_info()
        assert row_ref.manifest_profile_sha256 is not None
        assert artifacts.get_manifest(row_ref).canon == epoch_contract.epoch_canon_info()
        assert row == snapshot["rows"][0]
        assert batch.assessments[0].native_member_ref == receipt.assessments[0].amendment_ref
        assert doc_ref.kind == "lex.document" and doc_ref.manifest_profile_sha256 is None
        assert not artifacts.has(doc_ref.artifact_id)
        altered_assessment = receipt.assessments[0].model_copy(
            update={
                "amended_doc_ref": ArtifactRef(
                    artifact_id=epoch_contract.ArtifactID.model_validate(
                        semantic_epoch._raw_cas_hash(b"wrong-document-id")
                    ),
                    kind="lex.document",
                    media_type="text/plain",
                )
            }
        )
        altered_receipt = receipt.model_copy(update={"assessments": (altered_assessment,)})
        with pytest.raises(ValueError):
            semantic_epoch._verify_lex_snapshot(
                owner=owner,
                payload=owner.load_amendment_owner_snapshot(ref=receipt.owner_source_snapshot_ref),
                receipt=altered_receipt,
                expected_query=owner_query,
            )
        assert semantic_epoch._resolve_selected_reference_graph(
            artifacts, {"amendment": row_ref, "document_identity": doc_ref}
        ) == {semantic_epoch._selected_ref_identity(row_ref): row_ref.manifest_profile_sha256}
    finally:
        owner.close()


def test_lex_owner_row_role_is_checked_before_cas_or_snapshot_verifier(tmp_path: Path) -> None:
    db_path = tmp_path / "retagged-lex-owner.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            "CREATE TABLE lex_amendments (amendment_id VARCHAR, amended_doc_id VARCHAR, target_anchor VARCHAR, effective_from TIMESTAMP, created_at TIMESTAMP)"
        )
        con.execute(
            "CREATE TABLE lex_facts (doc_id VARCHAR, jurisdiction VARCHAR, top_domain VARCHAR)"
        )
        con.execute(
            "INSERT INTO lex_amendments VALUES ('a-1', 'doc-1', 'article-1', '2025-01-01', '2025-02-01')"
        )
        con.execute("INSERT INTO lex_facts VALUES ('doc-1', 'UA', 'fiscal')")
    owner = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path)
    store = FileSystemCAS(tmp_path / "cas")
    query = _amendment_query(knowledge_cutoff=b"2025-03-01T00:00:00Z")

    class RetaggedLexOwner:
        def __init__(self, source: LegalKnowledgeStore) -> None:
            self.source = source
            self.receipt = None
            self.snapshot_verify_calls = 0

        def resolve_amendment_window_denominator(self, *, query: Any) -> Any:
            receipt = self.source.resolve_amendment_window_denominator(query=query)
            first = receipt.assessments[0]
            wrong_ref = first.amendment_ref.model_copy(update={"kind": "l5.schema_regime"})
            changed = list(receipt.assessments)
            changed[0] = first.model_copy(update={"amendment_ref": wrong_ref})
            values = receipt.model_dump(mode="python")
            values["assessments"] = tuple(changed)
            values["denominator_hash"] = epoch_contract.epoch_semantic_content_hash(
                domain=epoch_contract.LEX_AMENDMENT_WINDOW_DENOMINATOR_DOMAIN,
                value={
                    "query": receipt.query.model_dump(mode="json"),
                    "snapshot_hash": receipt.owner_source_snapshot_content_hash,
                    "applicability_rule_version": receipt.applicability_rule_version,
                    "assessments": [row.model_dump(mode="json") for row in changed],
                },
            )
            self.receipt = epoch_contract.LegalAmendmentWindowDenominatorReceipt.model_validate(
                values
            )
            return self.receipt

        def load_amendment_owner_snapshot(self, *, ref: Any) -> bytes:
            return self.source.load_amendment_owner_snapshot(ref=ref)

        def verify_amendment_window_snapshot(
            self, *, source_rows: list[dict[str, object]], receipt: Any
        ) -> None:
            self.snapshot_verify_calls += 1
            self.source.verify_amendment_window_snapshot(source_rows=source_rows, receipt=receipt)

    retagged = RetaggedLexOwner(owner)
    adapter = semantic_epoch.LexEpochBoundaryOwnerAdapter(owner=retagged, artifacts=store)
    registration = semantic_epoch.EpochBoundarySourceRegistration(
        registration_id="retagged-lex-owner",
        owner_kind="lex_amendment_window",
        owner_source_ref="sha256:" + "2" * 64,
        opaque_scope_binding_ref="sha256:" + "3" * 64,
    )
    try:
        with pytest.raises(ValueError, match="owner artifact role mismatch"):
            adapter.resolve_complete_batch(registration=registration, owner_query=query)
        assert retagged.receipt is not None
        owner_receipt = owner.resolve_amendment_window_denominator(query=query)
        original_ref = owner_receipt.assessments[0].amendment_ref
        wrong_ref = retagged.receipt.assessments[0].amendment_ref
        assert wrong_ref.artifact_id == original_ref.artifact_id
        assert wrong_ref.media_type == original_ref.media_type
        assert wrong_ref.manifest_profile_sha256 == original_ref.manifest_profile_sha256
        assert wrong_ref.kind == "l5.schema_regime"
        assert retagged.snapshot_verify_calls == 0
        assert not store.has(retagged.receipt.owner_source_snapshot_ref.artifact_id)
        assert not store.has(wrong_ref.artifact_id)
    finally:
        owner.close()


def test_lex_window_disposition_is_recomputed_from_snapshot_before_epoch_admission(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "tampered-lex-disposition.duckdb"
    # Preserve explicit offsets in this synthetic source. The real TIMESTAMP
    # owner path stays covered by the fail-closed regression above.
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            "CREATE TABLE lex_amendments (amendment_id VARCHAR, amended_doc_id VARCHAR, target_anchor VARCHAR, effective_from TIMESTAMP, created_at VARCHAR)"
        )
        con.execute(
            "CREATE TABLE lex_facts (doc_id VARCHAR, jurisdiction VARCHAR, top_domain VARCHAR)"
        )
        con.execute(
            "INSERT INTO lex_amendments VALUES "
            "('a-early', 'doc-1', 'article-1', '2024-01-01', '2024-02-01T00:00:00Z'), "
            "('b-current', 'doc-1', 'article-1', '2025-01-01', '2025-01-02T00:00:00Z')"
        )
        con.execute("INSERT INTO lex_facts VALUES ('doc-1', 'UA', 'fiscal')")

    owner = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path)
    artifacts = FileSystemCAS(tmp_path / "cas")
    query = _amendment_query(knowledge_cutoff=b"2025-02-02T00:00:00Z")
    try:
        receipt = owner.resolve_amendment_window_denominator(query=query)
        payload = owner.load_amendment_owner_snapshot(ref=receipt.owner_source_snapshot_ref)
        rows = json.loads(payload)["rows"]

        legacy_values = receipt.model_dump(mode="python")
        legacy_values.pop("applicability_rule_version")
        with pytest.raises(ValidationError, match="applicability_rule_version"):
            epoch_contract.LegalAmendmentWindowDenominatorReceipt.model_validate(legacy_values)
        unknown_version_values = receipt.model_dump(mode="python")
        unknown_version_values["applicability_rule_version"] = (
            "polisyos.lex.amendment-window-decision.v0"
        )
        with pytest.raises(ValidationError, match="applicability_rule_version"):
            epoch_contract.LegalAmendmentWindowDenominatorReceipt.model_validate(
                unknown_version_values
            )

        assert receipt.predicate_class == "recomputed"
        overclaimed_values = receipt.model_dump(mode="python")
        overclaimed_values["predicate_class"] = "independently_reconciled"
        with pytest.raises(ValidationError, match="predicate_class"):
            epoch_contract.LegalAmendmentWindowDenominatorReceipt.model_validate(overclaimed_values)
        assert [row.disposition for row in receipt.assessments] == [
            "not_applicable",
            "applicable",
        ]
        semantic_epoch._verify_lex_snapshot(
            owner=owner,
            payload=payload,
            receipt=receipt,
            expected_query=query,
        )
        with pytest.raises(ValueError, match="Lex source partition"):
            owner.verify_amendment_window_snapshot(source_rows=rows[:1], receipt=receipt)
        with pytest.raises(ValueError, match="owner snapshot hash"):
            owner.verify_amendment_window_snapshot(
                source_rows=list(reversed(rows)), receipt=receipt
            )

        def rehash_receipt(
            *, query_value: Any = receipt.query, assessments_value: Any = receipt.assessments
        ) -> Any:
            assessments = tuple(assessments_value)
            values = receipt.model_dump(mode="python")
            values["query"] = query_value
            values["assessments"] = assessments
            values["denominator_hash"] = epoch_contract.epoch_semantic_content_hash(
                domain=epoch_contract.LEX_AMENDMENT_WINDOW_DENOMINATOR_DOMAIN,
                value={
                    "query": query_value.model_dump(mode="json"),
                    "snapshot_hash": receipt.owner_source_snapshot_content_hash,
                    "applicability_rule_version": receipt.applicability_rule_version,
                    "assessments": [row.model_dump(mode="json") for row in assessments],
                },
            )
            return epoch_contract.LegalAmendmentWindowDenominatorReceipt.model_validate(values)

        changed_to_not_applicable = list(receipt.assessments)
        changed_to_not_applicable[1] = changed_to_not_applicable[1].model_copy(
            update={"disposition": "not_applicable"}
        )
        changed_receipt = rehash_receipt(assessments_value=changed_to_not_applicable)
        with pytest.raises(ValueError, match="recomputed frozen source decisions"):
            owner.verify_amendment_window_snapshot(source_rows=rows, receipt=changed_receipt)

        changed_to_applicable = list(receipt.assessments)
        changed_to_applicable[0] = changed_to_applicable[0].model_copy(
            update={"disposition": "applicable"}
        )
        with pytest.raises(ValueError, match="recomputed frozen source decisions"):
            owner.verify_amendment_window_snapshot(
                source_rows=rows,
                receipt=rehash_receipt(assessments_value=changed_to_applicable),
            )

        reordered = rehash_receipt(assessments_value=reversed(receipt.assessments))
        with pytest.raises(ValueError, match="recomputed frozen source decisions"):
            owner.verify_amendment_window_snapshot(source_rows=rows, receipt=reordered)

        changed_jurisdiction = query.model_dump(mode="python")
        changed_jurisdiction["jurisdiction"] = "DE"
        mismatched_query = epoch_contract.LegalAmendmentWindowResolutionQuery.model_validate(
            changed_jurisdiction
        )
        with pytest.raises(ValueError, match="recomputed frozen source decision"):
            owner.verify_amendment_window_snapshot(
                source_rows=rows, receipt=rehash_receipt(query_value=mismatched_query)
            )

        changed_effect_date = query.model_dump(mode="python")
        changed_effect_date["valid_effect_value"] = date(2024, 3, 1)
        changed_effect_date["valid_effect_coordinate_ref"] = epoch_contract.native_coordinate_ref(
            family="lex_amendment_window",
            role="valid_effect",
            schema_profile=query.valid_effect_coordinate_schema_profile,
            coordinate_bytes=b"2024-03-01",
        )
        historical_query = epoch_contract.LegalAmendmentWindowResolutionQuery.model_validate(
            changed_effect_date
        )
        with pytest.raises(ValueError, match="recomputed frozen source decision"):
            owner.verify_amendment_window_snapshot(
                source_rows=rows, receipt=rehash_receipt(query_value=historical_query)
            )

        changed_purpose = query.model_dump(mode="python")
        changed_purpose["authority_purpose"] = "analysis"
        wrong_purpose_query = epoch_contract.LegalAmendmentWindowResolutionQuery.model_validate(
            changed_purpose
        )
        with pytest.raises(
            ValueError, match="owner receipt query differs from the selected request"
        ):
            semantic_epoch._verify_lex_snapshot(
                owner=owner,
                payload=payload,
                receipt=rehash_receipt(query_value=wrong_purpose_query),
                expected_query=query,
            )

        class MisstatedLexOwner:
            def __init__(self) -> None:
                self.verifier_calls = 0

            def resolve_amendment_window_denominator(self, *, query: Any) -> Any:
                assert query == changed_receipt.query
                return changed_receipt

            def load_amendment_owner_snapshot(self, *, ref: Any) -> bytes:
                return owner.load_amendment_owner_snapshot(ref=ref)

            def verify_amendment_window_snapshot(self, *, source_rows: Any, receipt: Any) -> None:
                self.verifier_calls += 1

        misstatement = MisstatedLexOwner()
        adapter = semantic_epoch.LexEpochBoundaryOwnerAdapter(
            owner=misstatement, artifacts=artifacts
        )
        registration = semantic_epoch.EpochBoundarySourceRegistration(
            registration_id="tampered-lex-disposition",
            owner_kind="lex_amendment_window",
            owner_source_ref="sha256:" + "2" * 64,
            opaque_scope_binding_ref="sha256:" + "3" * 64,
        )
        with pytest.raises(ValueError, match="recomputed source decision"):
            adapter.resolve_complete_batch(registration=registration, owner_query=query)
        assert misstatement.verifier_calls == 0
        assert not artifacts.has(receipt.owner_source_snapshot_ref.artifact_id)
    finally:
        owner.close()
