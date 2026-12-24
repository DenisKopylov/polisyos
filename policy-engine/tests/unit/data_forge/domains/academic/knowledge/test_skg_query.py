from __future__ import annotations

import hashlib
import json

import duckdb
import pytest

from polisyos.data_forge.domains.academic.knowledge import skg_query
from polisyos.data_forge.domains.academic.knowledge.skg_query import (
    PreparedSKGReadSchemaError,
    SKGQuery,
)
from polisyos.data_forge.domains.academic.knowledge.skg_store import ensure_skg_schema
from polisyos.ir.analytics.context import ContextProfile, IncomeLevel


def _seed_skg_tables(db_path) -> None:
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE ac_skg_edges (
                edge_id VARCHAR,
                src VARCHAR,
                dst VARCHAR,
                direction VARCHAR,
                n_articles INTEGER,
                article_refs VARCHAR,
                evidence_strength VARCHAR,
                confidence DOUBLE,
                scope_conditions VARCHAR
            )
            """
        )
        con.execute("CREATE TABLE ac_skg_versions (version_id INTEGER)")
        con.execute("CREATE TABLE ac_works (id VARCHAR PRIMARY KEY, title VARCHAR, year INTEGER)")
        con.execute(
            "CREATE TABLE ac_skg_articles (openalex_id VARCHAR PRIMARY KEY, retracted BOOLEAN)"
        )
        con.executemany(
            "INSERT INTO ac_skg_articles VALUES (?, FALSE)",
            [(work_id,) for work_id in ("W1", "W2", "W3", "W4", "W_cee", "W_runtime", "W_sim")],
        )
        con.execute(
            "CREATE TABLE ac_causal_claims ("
            "id VARCHAR PRIMARY KEY, work_id VARCHAR NOT NULL, cause VARCHAR NOT NULL, "
            "effect VARCHAR NOT NULL, direction VARCHAR, strength VARCHAR, mechanism VARCHAR, "
            "domain VARCHAR, trust_score FLOAT, strong_design_evidence BOOLEAN, "
            "design_quality_tier INTEGER, publish_blockers VARCHAR, candidate_layer VARCHAR)"
        )
        con.execute(
            """
            CREATE TABLE ac_skg_parameters (
                param_id VARCHAR,
                canonical_name VARCHAR,
                openalex_id VARCHAR,
                parameter_json VARCHAR,
                context_json VARCHAR
            )
            """
        )
        con.execute("INSERT INTO ac_works VALUES ('W-exact', 'Exact claim work', 2024)")
        con.execute(
            "INSERT INTO ac_causal_claims VALUES ("
            "'c-exact', 'W-exact', 'macro.tax', 'macro.employment', 'positive', "
            "'rct', 'exact mechanism', 'macro', 0.82, TRUE, 1, '', 'candidate')"
        )
        con.execute(
            """
            CREATE TABLE ac_skg_simulation_parameters (
                numeric_id VARCHAR,
                openalex_id VARCHAR,
                canonical_name VARCHAR,
                estimate_type VARCHAR,
                point_estimate DOUBLE,
                estimate_sign VARCHAR,
                unit VARCHAR,
                evidence_strength VARCHAR,
                confidence_interval_json VARCHAR,
                std_error DOUBLE,
                linked_claim_ids_json VARCHAR,
                linked_edges_json VARCHAR,
                context_json VARCHAR,
                source_layer VARCHAR,
                uncertainty_source VARCHAR,
                quality_flags_json VARCHAR
            )
            """
        )
        con.execute(
            """
            CREATE TABLE ac_skg_family_edges (
                family_edge_id VARCHAR,
                src_family VARCHAR,
                dst_family VARCHAR,
                direction VARCHAR,
                n_articles INTEGER,
                n_claims INTEGER,
                article_refs VARCHAR,
                claim_refs VARCHAR,
                evidence_strength VARCHAR,
                confidence DOUBLE,
                quality_signals_json VARCHAR
            )
            """
        )
        con.execute(
            """
            CREATE TABLE ac_skg_contested_edges (
                contested_edge_id VARCHAR,
                src_family VARCHAR,
                dst_family VARCHAR,
                n_articles INTEGER,
                n_claims INTEGER,
                article_refs VARCHAR,
                claim_refs VARCHAR,
                dominant_direction VARCHAR,
                resolution_status VARCHAR,
                runtime_support VARCHAR,
                evidence_strength VARCHAR,
                confidence DOUBLE,
                direction_histogram_json VARCHAR,
                quality_signals_json VARCHAR
            )
            """
        )
        con.execute(
            """
            CREATE TABLE ac_skg_context_profiles (
                profile_id VARCHAR,
                context_id VARCHAR
            )
            """
        )
        con.execute(
            """
            CREATE TABLE ac_skg_transport_scores (
                transport_id VARCHAR,
                edge_id VARCHAR,
                target_context_id VARCHAR,
                base_confidence DOUBLE,
                generic_penalty DOUBLE,
                context_match_reward DOUBLE,
                transport_confidence DOUBLE,
                match_mode VARCHAR,
                matched_moderators_json VARCHAR,
                skg_version INTEGER
            )
            """
        )
        con.execute(
            """
            CREATE TABLE ac_skg_moderation_edges (
                moderation_id VARCHAR,
                moderator VARCHAR
            )
            """
        )
        con.execute(
            """
            INSERT INTO ac_skg_edges VALUES
            ('e1', 'macro.tax', 'macro.employment', 'positive', 3, '["W1","W2"]', 'rct', 0.84, '["OECD"]'),
            ('e2', 'macro.inflation', 'macro.employment', 'negative', 2, '["W3"]', 'observational', 0.62, '["EU"]'),
            ('e3', 'health.bmi', 'health.mortality', 'positive', 2, '["W4"]', 'quasi_natural', 0.77, '["adults"]')
            """
        )
        con.execute(
            """
            INSERT INTO ac_skg_parameters VALUES (?, ?, ?, ?, ?)
            """,
            [
                "p1",
                "fiscal_multiplier",
                "W_cee",
                json.dumps(
                    {
                        "value": 1.4,
                        "ci_low": 1.1,
                        "ci_high": 1.7,
                        "unit": "ratio",
                    }
                ),
                json.dumps(
                    {
                        "context_id": "PL",
                        "income_level": "upper_middle",
                        "publication_year": 2020,
                        "institutional_quality": 0.6,
                    }
                ),
            ],
        )
        con.execute("INSERT INTO ac_skg_versions VALUES (5), (6)")
        con.execute("INSERT INTO ac_skg_context_profiles VALUES ('profile_pl', 'PL')")
    finally:
        con.close()


def test_query_prior_for_variables_filters_and_parses_json(tmp_path) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        rows = query.query_prior_for_variables(
            ["macro.tax", "macro.employment"],
            min_confidence=0.7,
            limit=10,
            domain="macro",
        )
    finally:
        query.close()

    assert len(rows) == 1
    edge = rows[0]
    assert edge["edge_id"] == "e1"
    assert edge["src"] == "macro.tax"
    assert edge["dst"] == "macro.employment"
    assert edge["n_articles"] == 3
    assert edge["article_refs"] == ["W1", "W2"]
    assert edge["scope_conditions"] == ["OECD"]
    assert edge["evidence_strength"] == "rct"
    assert edge["confidence"] == 0.84


def test_latest_version_and_snapshot_ref(tmp_path) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        version = query.latest_skg_version_id()
        snapshot = query.skg_snapshot_ref()
    finally:
        query.close()

    assert version == 6
    assert snapshot == f"duckdb://{db_path}#v6"


def test_skg_query_resolves_existing_version_ids(tmp_path) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        assert query.has_skg_version_id(version_id=5) is True
        assert query.has_skg_version_id(version_id=999) is False
    finally:
        query.close()


def test_query_parameters_parses_parameter_and_context(tmp_path) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        candidates = query.query_parameters("fiscal_multiplier")
    finally:
        query.close()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.parameter.name == "fiscal_multiplier"
    assert candidate.parameter.value == 1.4
    assert candidate.parameter.confidence_interval == (1.1, 1.7)
    assert "mapped:ci_low/ci_high->confidence_interval" in candidate.normalization_diagnostics
    assert candidate.source_context is not None
    assert candidate.source_context.context_id == "PL"


def test_evidence_parameter_normalizer_accepts_production_extraction_payload(
    monkeypatch,
) -> None:
    debug_messages: list[str] = []
    monkeypatch.setattr(
        skg_query.logger,
        "debug",
        lambda message, *args, **kwargs: debug_messages.append(str(message)),
    )

    diagnostics: list[str] = []
    parameter = SKGQuery._to_evidence_parameter(
        "economic.interest_rate",
        {
            "value": 0.31,
            "ci_low": 0.12,
            "ci_high": 0.44,
            "unit": "elasticity",
            "context_snippet": "Effect of 1% increase in interest rate on unemployment level",
            "pattern_name": "resolve_extract",
            "confidence": 0.85,
            "variable_hint": "economic.interest_rate",
        },
        diagnostics=diagnostics,
    )

    assert parameter is not None
    assert parameter.name == "economic.interest_rate"
    assert parameter.value == 0.31
    assert parameter.confidence_interval == (0.12, 0.44)
    assert parameter.heterogeneity_note == (
        "Effect of 1% increase in interest rate on unemployment level"
    )
    assert "pattern:resolve_extract" in parameter.transfer_conditions
    assert "extraction_confidence:0.85" in parameter.transfer_conditions
    assert diagnostics == [
        "mapped:variable_hint->name",
        "mapped:ci_low/ci_high->confidence_interval",
        "mapped:context_snippet->heterogeneity_note",
        "retained:pattern_name->transfer_conditions",
        "retained:confidence->transfer_conditions",
    ]
    assert not [
        message
        for message in debug_messages
        if "EvidenceParameter.model_validate fallback" in message
    ]


def test_query_parameters_enriches_transport_metadata(tmp_path) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)

    con = duckdb.connect(str(db_path))
    try:
        con.execute("INSERT INTO ac_skg_context_profiles VALUES ('profile_ua', 'UA')")
        con.execute("INSERT INTO ac_skg_moderation_edges VALUES ('m1', 'fiscal_multiplier')")
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        candidates = query.query_parameters(
            "fiscal_multiplier",
            target_context=ContextProfile(
                context_id="UA",
                income_level=IncomeLevel.UPPER_MIDDLE,
            ),
        )
    finally:
        query.close()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.transport_penalty > 0.0
    assert "moderation_edges:1" in candidate.transport_notes
    assert "transport_score_unavailable" in candidate.transport_notes


def test_query_parameters_resolves_canonical_gap_via_synonym_table(tmp_path) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)

    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE ac_skg_canonization_cache (
                raw_name VARCHAR,
                canonical_name VARCHAR,
                approved BOOLEAN
            )
            """
        )
        con.execute(
            """
            CREATE TABLE ac_skg_variable_synonyms (
                synonym VARCHAR,
                canonical_name VARCHAR,
                method VARCHAR,
                confidence DOUBLE,
                approved BOOLEAN
            )
            """
        )
        con.execute(
            """
            INSERT INTO ac_skg_variable_synonyms VALUES
            ('fiscal multiplier effect', 'fiscal_multiplier', 'manual', 1.0, TRUE)
            """
        )
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        candidates = query.query_parameters("fiscal multiplier effect")
    finally:
        query.close()

    assert len(candidates) == 1
    assert "canonical_gap_resolved" in candidates[0].quality_flags
    assert "canonical_gap_resolved" in candidates[0].transport_notes


def test_query_parameters_can_bridge_approved_canonical_to_observed_raw_name(
    tmp_path,
) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)

    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE ac_skg_variables (
                canonical_name VARCHAR,
                normalized_name VARCHAR,
                display_name VARCHAR,
                parent_name VARCHAR,
                approved_canonical_name VARCHAR,
                approved_parent_name VARCHAR,
                is_approved_canonical BOOLEAN,
                resolution_method VARCHAR,
                resolution_confidence DOUBLE,
                mention_count INTEGER
            )
            """
        )
        con.execute(
            """
            INSERT INTO ac_skg_parameters VALUES (?, ?, ?, ?, ?)
            """,
            [
                "p_runtime",
                "student_learning",
                "W_runtime",
                json.dumps(
                    {
                        "value": 0.35,
                        "ci_low": 0.2,
                        "ci_high": 0.5,
                        "unit": "sd",
                    }
                ),
                json.dumps({"context_id": "KE"}),
            ],
        )
        con.execute(
            """
            INSERT INTO ac_skg_variables VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                "student_learning",
                "student_learning",
                "Student learning",
                None,
                "education.learning_outcomes",
                None,
                True,
                "synonym",
                1.0,
                3,
            ],
        )
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        candidates = query.query_parameters(
            "education.learning_outcomes", require_simulation_ready=False
        )
    finally:
        query.close()

    assert len(candidates) == 1
    assert candidates[0].parameter.name == "education.learning_outcomes"
    assert candidates[0].parameter.value == 0.35
    assert "canonical_gap_resolved" in candidates[0].quality_flags


def test_query_parameters_prefers_simulation_ready_layer(tmp_path) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)

    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """
            INSERT INTO ac_skg_simulation_parameters VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                "n1",
                "W_sim",
                "fiscal_multiplier",
                "coefficient",
                1.1,
                "positive",
                "unitless",
                "rct",
                "[0.9, 1.3]",
                None,
                '["claim-1"]',
                '["edge-1"]',
                '{"context_id":"UA","income_level":"upper_middle"}',
                "simulation_ready",
                "confidence_interval",
                "[]",
            ],
        )
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        candidates = query.query_parameters("fiscal_multiplier")
    finally:
        query.close()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.source_layer == "simulation_ready"
    assert candidate.parameter.value == 1.1
    assert candidate.parameter.confidence_interval == (0.9, 1.3)
    assert candidate.linked_claim_ids == ("claim-1",)
    assert candidate.linked_edge_ids == ("edge-1",)


def test_query_prior_for_variables_hybrid_merges_family_and_exact(tmp_path) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)

    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """
            INSERT INTO ac_skg_family_edges VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                "fe1",
                "macro.tax",
                "macro.employment",
                "positive",
                5,
                4,
                '["W1","W2","W5","W6","W7"]',
                '["c1","c2","c3","c4"]',
                "meta_analysis",
                0.91,
                '{"conflict_flag": false}',
            ],
        )
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        rows = query.query_prior_for_variables(
            ["macro.tax", "macro.employment"],
            min_confidence=0.7,
            limit=10,
            edge_layer="hybrid",
        )
    finally:
        query.close()

    assert len(rows) == 1
    edge = rows[0]
    assert edge["candidate_layer"] == "hybrid"
    assert edge["n_articles"] == 5
    assert edge["confidence"] == 0.91
    assert sorted(edge["article_refs"]) == ["W1", "W2", "W5", "W6", "W7"]


def test_query_edge_support_uses_family_layer_and_conflict_flags(tmp_path) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)

    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """
            INSERT INTO ac_skg_family_edges VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                "fe2",
                "macro.tax",
                "macro.employment",
                "negative",
                3,
                3,
                '["W8","W9","W10"]',
                '["c8","c9","c10"]',
                "observational",
                0.73,
                '{"conflict_flag": true}',
            ],
        )
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        rows = query.query_edge_support(
            cause="macro.tax",
            effect="macro.employment",
            support_mode="hybrid",
            min_confidence=0.25,
        )
    finally:
        query.close()

    assert any(row.source_layer in {"family", "hybrid"} for row in rows)
    assert any(row.conflict_flag for row in rows)


def test_query_edge_support_can_bridge_runtime_canonical_to_observed_raw_edge(
    tmp_path,
) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)

    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE ac_skg_variables (
                canonical_name VARCHAR,
                normalized_name VARCHAR,
                display_name VARCHAR,
                parent_name VARCHAR,
                approved_canonical_name VARCHAR,
                approved_parent_name VARCHAR,
                is_approved_canonical BOOLEAN,
                resolution_method VARCHAR,
                resolution_confidence DOUBLE,
                mention_count INTEGER
            )
            """
        )
        con.execute("DELETE FROM ac_skg_edges")
        con.execute(
            """
            INSERT INTO ac_skg_edges VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                "e_runtime",
                "teacher_coaching_program",
                "student_learning",
                "positive",
                2,
                '["W1","W2"]',
                "rct",
                0.88,
                "[]",
            ],
        )
        con.execute(
            """
            INSERT INTO ac_skg_variables VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?), (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                "teacher_coaching_program",
                "teacher_coaching_program",
                "Teacher coaching program",
                None,
                "education.teacher_coaching",
                None,
                True,
                "synonym",
                1.0,
                4,
                "student_learning",
                "student_learning",
                "Student learning",
                None,
                "education.learning_outcomes",
                None,
                True,
                "synonym",
                1.0,
                4,
            ],
        )
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        rows = query.query_edge_support(
            cause="education.teacher_coaching",
            effect="education.learning_outcomes",
            support_mode="exact",
            min_confidence=0.25,
        )
    finally:
        query.close()

    assert rows
    assert rows[0].edge_id == "e_runtime"
    assert rows[0].src == "teacher_coaching_program"
    assert rows[0].dst == "student_learning"


def test_query_edge_support_prefers_db_backed_contested_rows(tmp_path) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)

    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """
            INSERT INTO ac_skg_contested_edges VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                "ce1",
                "macro.tax",
                "macro.employment",
                6,
                5,
                '["W1","W2","W8","W9","W10","W11"]',
                '["c1","c2","c8","c9","c10"]',
                "mixed",
                "contested",
                "MIXED",
                "meta_analysis",
                0.81,
                '{"positive": 3, "negative": 3}',
                '{"conflict_flag": true, "family_edge_count": 2}',
            ],
        )
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        rows = query.query_edge_support(
            cause="macro.tax",
            effect="macro.employment",
            support_mode="contested",
            min_confidence=0.25,
        )
    finally:
        query.close()

    assert rows
    assert rows[0].source_layer == "contested"
    assert rows[0].conflict_flag is True
    assert "directional_conflict" in rows[0].quality_flags


def test_query_claims_supports_contested_summary_mode(tmp_path) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)

    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            "INSERT INTO ac_skg_contested_edges VALUES ("
            "'ce-claims', 'macro.tax', 'macro.employment', 4, 3, "
            '\'["W8","W9","W10","W11"]\', \'["c8","c9","c10"]\', '
            "'mixed', 'contested', 'MIXED', 'observational', 0.71, "
            '\'{"positive": 2, "negative": 2}\', \'{"conflict_flag": true}\')'
        )
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        rows = query.query_claims(
            cause="macro.tax",
            effect="macro.employment",
            support_mode="contested_summary",
            min_trust=0.25,
        )
    finally:
        query.close()

    assert rows
    assert all(row.mechanism == "contested_summary" for row in rows)
    assert rows[0].evidence_strength is not None
    assert rows[0].evidence_strength.value == "observational"
    assert rows[0].evidence_strength_status.value == "candidate"
    assert rows[0].projection_binding.subject_kind == "edge_summary"
    assert rows[0].projection_binding.source_rows[0].source_table == ("ac_skg_contested_edges")
    assert rows[0].work_id == "W8"
    assert "strength" not in rows[0].model_dump()


def test_query_claims_exact_legacy_row_uses_claim_projection(tmp_path) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)
    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        rows = query.query_claims(
            cause="macro.tax",
            effect="macro.employment",
            support_mode="exact",
            min_trust=0.25,
        )
    finally:
        query.close()

    assert len(rows) == 1
    assert rows[0].legacy_strength_label == "rct"
    assert rows[0].evidence_strength is None
    assert rows[0].evidence_strength_status.value == "not_established"
    assert rows[0].projection_binding.subject_kind == "claim_row"
    assert "strength" not in rows[0].model_dump()


def test_query_claims_family_summary_establishes_only_explicit_evidence(
    tmp_path,
) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            "INSERT INTO ac_skg_family_edges VALUES ("
            "'fe-claims', 'macro.tax', 'macro.employment', 'positive', 5, 4, "
            "'[\"W1\",\"W2\"]', '[\"c1\",\"c2\"]', 'meta_analysis', 0.91, '{}')"
        )
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        rows = query.query_claims(
            cause="macro.tax",
            effect="macro.employment",
            support_mode="family",
            min_trust=0.25,
        )
    finally:
        query.close()

    assert len(rows) == 1
    assert rows[0].evidence_strength is not None
    assert rows[0].evidence_strength.value == "meta_analysis"
    assert rows[0].design_family_hint is None
    assert rows[0].claim_extraction_confidence is None
    assert rows[0].source_basis is None
    assert rows[0].projection_binding.source_rows[0].source_table == ("ac_skg_family_edges")
    assert rows[0].work_id == "W1"


def test_query_claims_hybrid_preserves_tied_explicit_theoretical_evidence(
    tmp_path,
) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            "UPDATE ac_skg_edges SET evidence_strength = 'theoretical' WHERE edge_id = 'e1'"
        )
        con.execute(
            "INSERT INTO ac_skg_family_edges VALUES "
            "('fe-tie', 'macro.tax', 'macro.employment', 'positive', 3, 3, "
            "'[\"W1\",\"W2\"]', '[\"c1\",\"c2\"]', 'theoretical', 0.8, '{}')"
        )
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        rows = query.query_claims(
            cause="macro.tax",
            effect="macro.employment",
            support_mode="hybrid",
            min_trust=0.25,
        )
    finally:
        query.close()

    assert len(rows) == 1
    assert rows[0].evidence_strength is not None
    assert rows[0].evidence_strength.value == "theoretical"
    assert len(rows[0].projection_binding.source_rows) == 2
    assert rows[0].work_id == "W1"


def test_query_claims_edge_summary_types_sql_null_as_not_established(tmp_path) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)
    con = duckdb.connect(str(db_path))
    try:
        con.execute("UPDATE ac_skg_edges SET evidence_strength = NULL WHERE edge_id = 'e1'")
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        rows = query.query_claims(
            cause="macro.tax",
            effect="macro.employment",
            support_mode="hybrid",
            min_trust=0.25,
        )
    finally:
        query.close()

    assert len(rows) == 1
    assert rows[0].evidence_strength is None
    assert rows[0].evidence_strength_status.value == "not_established"


def test_query_claims_decodes_persisted_declared_absence(tmp_path) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            "UPDATE ac_skg_edges SET evidence_strength = 'not_established' WHERE edge_id = 'e1'"
        )
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        rows = query.query_claims(
            cause="macro.tax",
            effect="macro.employment",
            support_mode="hybrid",
            min_trust=0.25,
        )
    finally:
        query.close()

    assert len(rows) == 1
    assert rows[0].evidence_strength is None
    assert rows[0].evidence_strength_status.value == "not_established"
    assert rows[0].model_dump(mode="json")["evidence_strength"] is None


def test_query_edge_support_pairs_declared_absence_with_status(tmp_path) -> None:
    """The typed edge-support boundary must not expose a bare storage token."""

    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            "UPDATE ac_skg_edges SET evidence_strength = 'not_established' WHERE edge_id = 'e1'"
        )
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        rows = query.query_edge_support(
            cause="macro.tax",
            effect="macro.employment",
            support_mode="exact",
            min_confidence=0.25,
        )
    finally:
        query.close()

    assert len(rows) == 1
    assert rows[0].evidence_strength is None
    assert rows[0].evidence_strength_status.value == "not_established"


def test_query_claims_hybrid_ignores_declared_absence_when_evidence_exists(
    tmp_path,
) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            "UPDATE ac_skg_edges SET evidence_strength = 'not_established' WHERE edge_id = 'e1'"
        )
        con.execute(
            "INSERT INTO ac_skg_family_edges VALUES "
            "('fe-established', 'macro.tax', 'macro.employment', 'positive', 2, 2, "
            "'[\"W1\",\"W2\"]', '[\"c1\",\"c2\"]', 'rct', 0.8, '{}')"
        )
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        rows = query.query_claims(
            cause="macro.tax",
            effect="macro.employment",
            support_mode="hybrid",
            min_trust=0.25,
        )
    finally:
        query.close()

    assert len(rows) == 1
    assert rows[0].evidence_strength is not None
    assert rows[0].evidence_strength.value == "rct"
    assert rows[0].evidence_strength_status.value == "candidate"
    assert len(rows[0].projection_binding.source_rows) == 2


def test_query_edge_transport_reads_target_context_scores(tmp_path) -> None:
    db_path = tmp_path / "skg.duckdb"
    _seed_skg_tables(db_path)

    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """
            INSERT INTO ac_skg_transport_scores VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                "tr1",
                "edge-1",
                "UA",
                0.8,
                0.1,
                0.05,
                0.75,
                "exact",
                '[{"moderator":"institutional_quality"}]',
                1,
            ],
        )
    finally:
        con.close()

    query = SKGQuery(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        rows = query.query_edge_transport(["edge-1"], target_context_id="UA")
    finally:
        query.close()

    assert len(rows) == 1
    assert rows[0].edge_id == "edge-1"
    assert rows[0].transport_confidence == 0.75
    assert rows[0].matched_moderators_count == 1


def test_prepared_read_tracks_source_mutation_between_transactions(tmp_path) -> None:
    db_path = tmp_path / "prepared-skg.duckdb"
    _seed_skg_tables(db_path)
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            "INSERT INTO ac_skg_simulation_parameters VALUES "
            "('n1', 'W1', 'fiscal_multiplier', 'coefficient', 1.1, 'positive', "
            "'unitless', 'rct', '[0.9,1.3]', NULL, '[]', '[]', "
            "'{\"context_id\":\"UA\"}', 'simulation_ready', 'confidence_interval', '[]')"
        )

    prepared = SKGQuery.prepare_read(db_path=db_path, index_dir=tmp_path)
    try:
        before = prepared.query.query_parameters("fiscal_multiplier")
        assert before[0].parameter.value == 1.1
        original_sha256 = prepared.source_snapshot_sha256
    finally:
        prepared.close()

    with duckdb.connect(str(db_path)) as writer:
        writer.execute(
            "UPDATE ac_skg_simulation_parameters SET point_estimate=2.4 WHERE numeric_id='n1'"
        )
    current = SKGQuery.prepare_read(db_path=db_path, index_dir=tmp_path)
    try:
        refreshed = current.query.query_parameters("fiscal_multiplier")
        assert refreshed[0].parameter.value == 2.4
        assert current.source_snapshot_sha256 != original_sha256
    finally:
        current.close()


def test_prepared_read_binding_tracks_all_source_bytes(tmp_path) -> None:
    db_path = tmp_path / "unrelated-row.duckdb"
    _seed_skg_tables(db_path)
    with duckdb.connect(str(db_path)) as writer:
        writer.execute("CREATE TABLE unrelated_rows (value VARCHAR)")
        writer.execute("INSERT INTO unrelated_rows VALUES ('before')")

    original = SKGQuery.prepare_read(db_path=db_path, index_dir=tmp_path)
    original_binding = original.cache_binding(selector_version="scientist.node_fixture@1.0.0")
    original_sha256 = original.source_snapshot_sha256
    original.close()

    with duckdb.connect(str(db_path)) as writer:
        writer.execute("UPDATE unrelated_rows SET value='after'")
    current = SKGQuery.prepare_read(db_path=db_path, index_dir=tmp_path)
    try:
        current_binding = current.cache_binding(selector_version="scientist.node_fixture@1.0.0")
        assert current.source_snapshot_sha256 != original_sha256
        assert current_binding != original_binding
        assert current_binding["source_snapshot_sha256"] == current.source_snapshot_sha256
        assert current_binding["source_snapshot_sha256"] != original_sha256
    finally:
        current.close()


def test_prepared_read_static_helper_does_not_record_bound_query_execution(
    tmp_path,
) -> None:
    """Only a successful SELECT/WITH on the prepared connection is recorded."""
    db_path = tmp_path / "prepared-owner.duckdb"
    other_path = tmp_path / "other-owner.duckdb"
    _seed_skg_tables(db_path)
    _seed_skg_tables(other_path)

    prepared = SKGQuery.prepare_read(db_path=db_path, index_dir=tmp_path)
    try:
        marker = prepared.query_execution_marker()
        assert prepared.query.confidence_layer_vintage(other_path) is None
        prepared.query.require_forwardable_confidence(other_path)
        assert prepared.query_fingerprints_since(marker) == ()

        prepared.query.query_parameters("macro.tax")
        assert prepared.query_fingerprints_since(marker)
    finally:
        prepared.close()


def test_prepared_read_uses_source_connection_without_temporary_clone(
    tmp_path,
    monkeypatch,
) -> None:
    """Prepared reads retain one read-only source connection and create no DB copy."""
    db_path = tmp_path / "source.duckdb"
    _seed_skg_tables(db_path)
    original_sha256 = skg_query._file_sha256(db_path)
    original_files = set(tmp_path.iterdir())
    original_connect = duckdb.connect
    opens: list[tuple[str, bool]] = []

    def track_connection(path, *args, **kwargs):
        opens.append((str(path), bool(kwargs.get("read_only", False))))
        return original_connect(path, *args, **kwargs)

    monkeypatch.setattr(skg_query.duckdb, "connect", track_connection)
    prepared = SKGQuery.prepare_read(db_path=db_path, index_dir=tmp_path)
    try:
        prepared.query.query_parameters("macro.tax")
        assert opens == [(str(db_path.resolve()), True)]
        assert set(tmp_path.iterdir()) == original_files
        assert skg_query._file_sha256(db_path) == original_sha256
    finally:
        prepared.close()


def _seed_credal_read_source(db_path) -> None:
    """Create the exact SKG tables consumed by the source-bound K_ref reader."""
    with duckdb.connect(str(db_path)) as con:
        ensure_skg_schema(con)
        con.execute("INSERT INTO ac_skg_versions(version_id) VALUES (7)")
        con.execute(
            "INSERT INTO ac_skg_variables "
            "(canonical_name, normalized_name, display_name, approved_canonical_name, "
            "is_approved_canonical, resolution_method, resolution_confidence, mention_count) "
            "VALUES ('global.tax_rate','global.tax_rate','Tax rate','global.tax_rate',TRUE,"
            "'controlled_fixture',0.95,5),"
            "('government.balance','government.balance','Balance','government.balance',TRUE,"
            "'controlled_fixture',0.95,5)"
        )
        con.execute(
            "INSERT INTO ac_skg_variable_synonyms(synonym, canonical_name, method, confidence, approved) "
            "VALUES ('tax rate','global.tax_rate','controlled_fixture',0.95,TRUE)"
        )
        con.execute(
            "INSERT INTO ac_skg_edges "
            "(edge_id, src, dst, direction, n_articles, article_refs, evidence_strength, "
            "confidence, scope_conditions, candidate_layer, quality_signals_json) VALUES "
            "('tax-balance','global.tax_rate','government.balance','increases',3,'[]','strong',"
            "0.9,'[]','controlled','{}')"
        )
        con.execute(
            "INSERT INTO ac_skg_family_edges "
            "(family_edge_id, src_family, dst_family, direction, n_articles, n_claims, "
            "article_refs, claim_refs, evidence_strength, confidence, candidate_layer, "
            "quality_signals_json) VALUES ('family-a','tax','balance','increases',3,2,'[]','[]',"
            "'strong',0.9,'controlled','{}')"
        )
        con.execute(
            "INSERT INTO ac_skg_moderation_edges "
            "(moderation_id, base_cause, base_effect, moderator, direction_of_mod, "
            "interaction_coeff, interaction_pvalue, evidence_count, confidence, match_quality, "
            "alignment_source, source_refs, skg_version) VALUES "
            "('moderation-a','global.tax_rate','government.balance','cells.output','decreases',"
            "-0.2,0.05,3,0.9,'exact_claim_ref','controlled_fixture','[]',7)"
        )
        con.execute(
            "INSERT INTO ac_skg_contested_edges "
            "(contested_edge_id, src_family, dst_family, article_refs, claim_refs, dominant_direction, "
            "resolution_status, runtime_support, evidence_strength, confidence, positive_weight, "
            "negative_weight, mixed_weight, direction_histogram_json, quality_signals_json) VALUES "
            "('contested-a','tax','balance','[]','[\"claim-a\"]','increases','resolved','strong',"
            "'strong',0.8,1.0,0.0,0.0,'{}','{\"exact_edge_ids\":[\"tax-balance\"]}')"
        )
        con.execute("CREATE TABLE ac_causal_claims_raw (synthetic BOOLEAN)")
        con.execute("INSERT INTO ac_causal_claims_raw VALUES (TRUE)")
        con.execute(
            "CREATE TABLE ac_causal_claims ("
            "id VARCHAR PRIMARY KEY, work_id VARCHAR NOT NULL, cause VARCHAR NOT NULL, "
            "effect VARCHAR NOT NULL, direction VARCHAR, strength VARCHAR, mechanism VARCHAR, "
            "domain VARCHAR, trust_score FLOAT, strong_design_evidence BOOLEAN, "
            "design_quality_tier INTEGER, publish_blockers VARCHAR, candidate_layer VARCHAR)"
        )
        con.execute("CREATE TABLE ac_works (id VARCHAR PRIMARY KEY, title VARCHAR, year INTEGER)")
        con.execute("INSERT INTO ac_works VALUES ('work-a','Controlled work',2025)")
        con.execute(
            "INSERT INTO ac_causal_claims VALUES "
            "('claim-a','work-a','global.tax_rate','government.balance','positive','rct',"
            "'controlled mechanism','macro',0.9,TRUE,4,'[]','controlled')"
        )


def test_prepared_read_exposes_typed_credal_rows_on_bound_source(tmp_path) -> None:
    db_path = tmp_path / "credal-source.duckdb"
    _seed_credal_read_source(db_path)

    prepared = SKGQuery.prepare_read(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        marker = prepared.query_execution_marker()
        snapshot = prepared.read_credal_source_rows()
        assert snapshot.version_id == 7
        assert prepared.query_version == "skg-query-read.v3"
        assert snapshot.source_snapshot_ref == prepared.source_snapshot_ref
        assert snapshot.source_snapshot_sha256 == prepared.source_snapshot_sha256
        assert prepared.matches_path(db_path)
        assert not prepared.matches_path(tmp_path / "other.duckdb")
        assert snapshot.variables[0].canonical_name == "global.tax_rate"
        assert snapshot.variables[1].canonical_name == "government.balance"
        assert snapshot.variable_synonyms[0].synonym == "tax rate"
        assert snapshot.causal_edges[0].edge_id == "tax-balance"
        assert snapshot.family_edges[0].family_edge_id == "family-a"
        assert snapshot.moderation_edges[0].moderation_id == "moderation-a"
        assert snapshot.contested_edges[0].claim_refs == '["claim-a"]'
        assert snapshot.causal_claim_results[0].id == "claim-a"
        assert snapshot.synthetic_column_present is True
        assert snapshot.synthetic_values == (True,)
        assert len(prepared.query_fingerprints_since(marker)) >= 10
        assert prepared.source_generation_matches()
        assert not hasattr(snapshot, "execute")
        assert not hasattr(snapshot, "connection")
    finally:
        prepared.close()

    with pytest.raises(RuntimeError, match="prepared_skg_read_closed"):
        prepared.read_credal_source_rows()


def test_prepared_read_stream_replays_all_fixed_credal_rows_without_exposing_connection(
    tmp_path,
) -> None:
    db_path = tmp_path / "credal-stream-source.duckdb"
    _seed_credal_read_source(db_path)
    prepared = SKGQuery.prepare_read(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        stream = prepared._prepare_credal_source_stream()
        variables = tuple(stream.iter_variables())
        assert stream.source_snapshot_ref == prepared.source_snapshot_ref
        assert stream.source_snapshot_sha256 == prepared.source_snapshot_sha256
        assert stream.version_id == 7
        assert tuple(stream.iter_variables()) == variables
        assert [row.canonical_name for row in variables] == [
            "global.tax_rate",
            "government.balance",
        ]
        assert [row.edge_id for row in stream.iter_causal_edges()] == ["tax-balance"]
        assert [row.family_edge_id for row in stream.iter_family_edges()] == ["family-a"]
        assert [row.moderation_id for row in stream.iter_moderation_edges()] == ["moderation-a"]
        assert [row.contested_edge_id for row in stream.iter_contested_edges()] == ["contested-a"]
        assert [row.id for row in stream.iter_causal_claim_results()] == ["claim-a"]
        assert tuple(stream.iter_synthetic_values()) == (True,)
        assert prepared.source_generation_matches()
        assert not hasattr(stream, "connection")
        assert not hasattr(stream, "prepared_read")
    finally:
        prepared.close()


def test_prepared_read_refuses_first_missing_credal_relation_before_row_reads(
    tmp_path,
) -> None:
    db_path = tmp_path / "incomplete-credal-source.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute("CREATE TABLE ac_skg_versions (version_id INTEGER)")
        con.execute("INSERT INTO ac_skg_versions VALUES (7)")
    with db_path.open("rb") as stream:
        original_digest = hashlib.file_digest(stream, "sha256").hexdigest()

    prepared = SKGQuery.prepare_read(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        marker = prepared.query_execution_marker()
        with pytest.raises(PreparedSKGReadSchemaError) as raised:
            prepared.read_credal_source_rows()
        assert raised.value.code == "prepared_skg_read_query_basis_invalid"
        assert raised.value.query_id == "variables"
        assert prepared.query_fingerprints_since(marker) == ()
    finally:
        prepared.close()
    with db_path.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == original_digest


@pytest.mark.parametrize(
    ("replacement_sql", "expected_query_id"),
    [
        (("DROP TABLE ac_skg_moderation_edges",), "moderation_edges"),
        (
            (
                "DROP TABLE ac_skg_moderation_edges",
                "CREATE TABLE ac_skg_moderation_edges (moderation_id VARCHAR)",
            ),
            "moderation_edges",
        ),
        (("DROP TABLE ac_works",), "causal_claim_results_v2"),
    ],
    ids=("missing-late-table", "missing-late-column", "missing-claim-join-table"),
)
def test_prepared_read_refuses_late_credal_query_schema_before_row_reads(
    tmp_path,
    replacement_sql: tuple[str, ...],
    expected_query_id: str,
) -> None:
    db_path = tmp_path / "late-incomplete-credal-source.duckdb"
    _seed_credal_read_source(db_path)
    with duckdb.connect(str(db_path)) as con:
        for statement in replacement_sql:
            con.execute(statement)
    with db_path.open("rb") as stream:
        original_digest = hashlib.file_digest(stream, "sha256").hexdigest()

    prepared = SKGQuery.prepare_read(db_path=db_path, index_dir=tmp_path / "idx")
    try:
        marker = prepared.query_execution_marker()
        with pytest.raises(PreparedSKGReadSchemaError) as raised:
            prepared.read_credal_source_rows()
        assert raised.value.code == "prepared_skg_read_query_basis_invalid"
        assert raised.value.query_id == expected_query_id
        assert prepared.query_fingerprints_since(marker) == ()
    finally:
        prepared.close()
    with db_path.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == original_digest


def test_prepared_read_refuses_source_generation_change_during_typed_read(
    tmp_path,
    monkeypatch,
) -> None:
    db_path = tmp_path / "credal-generation-change.duckdb"
    _seed_credal_read_source(db_path)
    prepared = SKGQuery.prepare_read(db_path=db_path, index_dir=tmp_path / "idx")
    generation_checks = iter((True, False))
    monkeypatch.setattr(
        type(prepared),
        "source_generation_matches",
        lambda self: next(generation_checks),
    )
    try:
        with pytest.raises(
            ValueError,
            match="prepared_skg_read_source_changed_during_read",
        ):
            prepared.read_credal_source_rows()
    finally:
        prepared.close()
