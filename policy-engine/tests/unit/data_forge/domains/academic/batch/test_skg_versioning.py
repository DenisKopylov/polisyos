from __future__ import annotations

import json
import tempfile
from pathlib import Path

import duckdb
import pytest

from polisyos.data_forge.domains.academic.knowledge.skg_store import (
    ArticleEvidence,
    aggregate_edge_confidence,
    ensure_skg_schema,
)
from polisyos.data_forge.domains.academic.knowledge.skg_versioning import SKGVersionManager


def test_skg_version_manager_create_and_finalize() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "skg.duckdb"
        con = duckdb.connect(str(db_path))
        try:
            mgr = SKGVersionManager()
            version = mgr.create_version(con, description="test")
            mgr.finalize_version(con, version_id=version, n_articles=10, n_edges=20, n_variables=30)
            row = con.execute(
                "SELECT version_id, n_articles, n_edges, n_variables FROM ac_skg_versions WHERE version_id = ?",
                [version],
            ).fetchone()
        finally:
            con.close()

        assert row is not None
        assert int(row[1]) == 10
        assert int(row[2]) == 20
        assert int(row[3]) == 30


def test_skg_version_manager_handle_retraction_removes_or_updates_edges() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "skg.duckdb"
        con = duckdb.connect(str(db_path))
        try:
            ensure_skg_schema(con)
            con.execute(
                """
                INSERT INTO ac_skg_articles(openalex_id, doi, title, year, cited_by_count, extraction_json, context_json, skg_version)
                VALUES
                ('W1', '10.1/a', 'A', 2020, 5, '{}', '{}', 1),
                ('W2', '10.1/b', 'B', 2021, 6, '{}', '{}', 1)
                """
            )
            con.execute(
                """
                INSERT INTO ac_skg_edges(edge_id, src, dst, direction, n_articles, article_refs, evidence_strength, confidence, scope_conditions)
                VALUES
                ('e1', 'x', 'y', 'positive', 2, ?, 'observational', 0.6, '[]')
                """,
                [json.dumps(["W1", "W2"])],
            )
            con.execute(
                """
                INSERT INTO ac_skg_edge_evidence(
                    edge_id, claim_id, openalex_id, src, dst, direction,
                    evidence_strength, confidence, skg_version
                ) VALUES
                ('e1', 'c1', 'W1', 'x', 'y', 'positive', 'rct', 0.9, 1),
                ('e1', 'c2', 'W2', 'x', 'y', 'positive', 'observational', 0.6, 1)
                """
            )

            mgr = SKGVersionManager()
            report = mgr.handle_retraction(con, "W1")

            row = con.execute(
                "SELECT n_articles, article_refs FROM ac_skg_edges WHERE edge_id='e1'"
            ).fetchone()
            article_row = con.execute(
                "SELECT retracted FROM ac_skg_articles WHERE openalex_id='W1'"
            ).fetchone()
            quality_row = con.execute(
                "SELECT confidence, evidence_strength, quality_signals_json FROM ac_skg_edges WHERE edge_id='e1'"
            ).fetchone()
            repeated_report = mgr.handle_retraction(con, "W1")
        finally:
            con.close()

        assert "e1" in report["affected_edges"]
        assert row is not None
        assert int(row[0]) == 1
        assert json.loads(str(row[1])) == ["W2"]
        assert bool(article_row[0]) is True
        assert quality_row is not None
        assert float(quality_row[0]) == pytest.approx(
            aggregate_edge_confidence(
                [ArticleEvidence("observational", 0.6, publication_year=2021)]
            )
        )
        assert quality_row[1] == "observational"
        assert json.loads(str(quality_row[2]))["publication_status_recomputed_from_work_evidence"]
        assert repeated_report == {"affected_edges": [], "removed_edges": []}


def test_unknown_retraction_status_does_not_apply_partial_batch() -> None:
    class _OpenAlexStub:
        def get_work(self, openalex_id: str) -> dict[str, bool]:
            if openalex_id == "W1":
                return {"is_retracted": True}
            return {}

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "skg.duckdb"
        con = duckdb.connect(str(db_path))
        try:
            ensure_skg_schema(con)
            con.execute(
                """
                INSERT INTO ac_skg_articles(
                    openalex_id, doi, title, year, cited_by_count,
                    extraction_json, context_json, retracted, skg_version
                ) VALUES
                ('W1', '10.1/a', 'A', 2020, 5, '{}', '{}', FALSE, 1),
                ('W2', '10.1/b', 'B', 2021, 6, '{}', '{}', FALSE, 1)
                """
            )

            with pytest.raises(ValueError, match="publication status unknown: W2"):
                SKGVersionManager().check_retractions(con, _OpenAlexStub())

            rows = con.execute(
                "SELECT openalex_id, retracted FROM ac_skg_articles ORDER BY openalex_id"
            ).fetchall()
        finally:
            con.close()

    assert rows == [("W1", False), ("W2", False)]


def test_retraction_and_reinstatement_rebuild_the_active_edge_snapshot() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "skg.duckdb"
        con = duckdb.connect(str(db_path))
        try:
            ensure_skg_schema(con)
            con.execute(
                """
                INSERT INTO ac_skg_articles(
                    openalex_id, doi, title, year, cited_by_count,
                    extraction_json, context_json, retracted, skg_version
                ) VALUES
                ('W1', '10.1/a', 'A', 2020, 5, '{}', '{}', FALSE, 1),
                ('W2', '10.1/b', 'B', 2021, 6, '{}', '{}', FALSE, 1)
                """
            )
            con.execute(
                """
                INSERT INTO ac_skg_edges(
                    edge_id, src, dst, direction, n_articles, article_refs,
                    evidence_strength, confidence
                ) VALUES ('e1', 'x', 'y', 'positive', 2, '["W1", "W2"]', 'rct', 0.95)
                """
            )
            con.execute(
                """
                INSERT INTO ac_skg_edge_evidence(
                    edge_id, claim_id, openalex_id, src, dst, direction,
                    evidence_strength, confidence, skg_version
                ) VALUES
                ('e1', 'c1', 'W1', 'x', 'y', 'positive', 'rct', 0.9, 1),
                ('e1', 'c2', 'W2', 'x', 'y', 'positive', 'observational', 0.6, 1)
                """
            )

            manager = SKGVersionManager()
            retracted = manager.handle_retraction(con, "W1")
            after_retraction = con.execute(
                "SELECT article_refs, n_articles FROM ac_skg_edges WHERE edge_id='e1'"
            ).fetchone()
            reinstated = manager.handle_reinstatement(con, "W1")
            after_reinstatement = con.execute(
                "SELECT article_refs, n_articles, confidence FROM ac_skg_edges WHERE edge_id='e1'"
            ).fetchone()
        finally:
            con.close()

    assert retracted == {"affected_edges": ["e1"], "removed_edges": []}
    assert after_retraction == ('["W2"]', 1)
    assert reinstated == {"affected_edges": ["e1"], "removed_edges": []}
    assert after_reinstatement is not None
    assert json.loads(str(after_reinstatement[0])) == ["W1", "W2"]
    assert after_reinstatement[1] == 2
    assert float(after_reinstatement[2]) == pytest.approx(
        aggregate_edge_confidence(
            [
                ArticleEvidence("rct", 0.9, publication_year=2020),
                ArticleEvidence("observational", 0.6, publication_year=2021),
            ]
        )
    )


def test_check_retractions_applies_source_reinstatement() -> None:
    class _OpenAlexStub:
        def get_work(self, openalex_id: str) -> dict[str, bool]:
            assert openalex_id == "W1"
            return {"is_retracted": False}

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "skg.duckdb"
        con = duckdb.connect(str(db_path))
        try:
            ensure_skg_schema(con)
            con.execute(
                """
                INSERT INTO ac_skg_articles(
                    openalex_id, doi, title, year, cited_by_count,
                    extraction_json, context_json, retracted, skg_version
                ) VALUES ('W1', '10.1/a', 'A', 2020, 5, '{}', '{}', TRUE, 1)
                """
            )

            changed = SKGVersionManager().check_retractions(con, _OpenAlexStub())
            row = con.execute(
                "SELECT retracted FROM ac_skg_articles WHERE openalex_id='W1'"
            ).fetchone()
        finally:
            con.close()

    assert changed == []
    assert row == (False,)


def test_retraction_rolls_back_status_and_edges_when_recompute_fails(monkeypatch) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "skg.duckdb"
        con = duckdb.connect(str(db_path))
        try:
            ensure_skg_schema(con)
            con.execute(
                """
                INSERT INTO ac_skg_articles(
                    openalex_id, doi, title, year, cited_by_count,
                    extraction_json, context_json, retracted, skg_version
                ) VALUES ('W1', '10.1/a', 'A', 2020, 5, '{}', '{}', FALSE, 1)
                """
            )
            con.execute(
                """
                INSERT INTO ac_skg_edges(
                    edge_id, src, dst, direction, n_articles, article_refs,
                    evidence_strength, confidence
                ) VALUES ('e1', 'x', 'y', 'positive', 1, '["W1"]', 'rct', 0.9)
                """
            )
            con.execute(
                """
                INSERT INTO ac_skg_edge_evidence(
                    edge_id, claim_id, openalex_id, src, dst, direction,
                    evidence_strength, confidence, skg_version
                ) VALUES ('e1', 'c1', 'W1', 'x', 'y', 'positive', 'rct', 0.9, 1)
                """
            )

            def _fail_recompute(_conn: duckdb.DuckDBPyConnection, _openalex_id: str) -> dict:
                raise RuntimeError("injected recomputation failure")

            monkeypatch.setattr(
                SKGVersionManager,
                "_recompute_publication_edges",
                staticmethod(_fail_recompute),
            )
            with pytest.raises(RuntimeError, match="injected recomputation failure"):
                SKGVersionManager().handle_retraction(con, "W1")

            article = con.execute(
                "SELECT retracted FROM ac_skg_articles WHERE openalex_id='W1'"
            ).fetchone()
            edge = con.execute(
                "SELECT article_refs, n_articles, confidence FROM ac_skg_edges WHERE edge_id='e1'"
            ).fetchone()
        finally:
            con.close()

    assert article == (False,)
    assert edge == ('["W1"]', 1, 0.9)


def test_publication_status_replay_is_monotonic_idempotent_and_atomic(
    tmp_path, monkeypatch
) -> None:
    from datetime import UTC, datetime

    with tempfile.TemporaryDirectory(dir=tmp_path) as tmpdir:
        db_path = Path(tmpdir) / "skg.duckdb"
        con = duckdb.connect(str(db_path))
        try:
            ensure_skg_schema(con)
            con.execute(
                """
                INSERT INTO ac_skg_articles(
                    openalex_id, title, year, extraction_json, context_json, retracted, skg_version
                ) VALUES ('W1', 'A', 2020, '{}', '{}', FALSE, 1)
                """
            )
            con.execute(
                """
                INSERT INTO ac_skg_edges(
                    edge_id, src, dst, direction, n_articles, article_refs,
                    evidence_strength, confidence
                ) VALUES ('e1', 'x', 'y', 'positive', 1, '["W1"]', 'rct', 0.9)
                """
            )
            con.execute(
                """
                INSERT INTO ac_skg_edge_evidence(
                    edge_id, claim_id, openalex_id, src, dst, direction,
                    evidence_strength, confidence, skg_version
                ) VALUES ('e1', 'c1', 'W1', 'x', 'y', 'positive', 'rct', 0.9, 1)
                """
            )
            manager = SKGVersionManager()
            first_ref = "sha256:" + "a" * 64
            first_source = "sha256:" + "b" * 64
            first = manager.apply_publication_status_replay(
                con,
                publication_statuses={"W1": "retracted"},
                effective_at=datetime(2025, 1, 1, tzinfo=UTC),
                status_replay_ref=first_ref,
                status_source_ref=first_source,
            )
            repeated = manager.apply_publication_status_replay(
                con,
                publication_statuses={"W1": "retracted"},
                effective_at=datetime(2025, 1, 1, tzinfo=UTC),
                status_replay_ref=first_ref,
                status_source_ref=first_source,
            )
            with pytest.raises(ValueError, match="publication status replay stale for work: W1"):
                manager.apply_publication_status_replay(
                    con,
                    publication_statuses={"W1": "active"},
                    effective_at=datetime(2024, 6, 1, tzinfo=UTC),
                    status_replay_ref="sha256:" + "c" * 64,
                    status_source_ref="sha256:" + "d" * 64,
                )
            with pytest.raises(
                ValueError,
                match="publication status replay equal-time conflict for work: W1",
            ):
                manager.apply_publication_status_replay(
                    con,
                    publication_statuses={"W1": "active"},
                    effective_at=datetime(2025, 1, 1, tzinfo=UTC),
                    status_replay_ref="sha256:" + "e" * 64,
                    status_source_ref="sha256:" + "f" * 64,
                )
            version_count_before_failure = con.execute(
                "SELECT COUNT(*) FROM ac_skg_versions"
            ).fetchone()[0]

            def fail_recompute(*_args, **_kwargs):
                raise RuntimeError("injected replay recomputation failure")

            monkeypatch.setattr(
                SKGVersionManager,
                "_recompute_publication_edges_for_works",
                staticmethod(fail_recompute),
            )
            with pytest.raises(RuntimeError, match="injected replay recomputation failure"):
                manager.apply_publication_status_replay(
                    con,
                    publication_statuses={"W1": "active"},
                    effective_at=datetime(2025, 2, 1, tzinfo=UTC),
                    status_replay_ref="sha256:" + "1" * 64,
                    status_source_ref="sha256:" + "2" * 64,
                )
            article = con.execute(
                "SELECT retracted, skg_version FROM ac_skg_articles WHERE openalex_id = 'W1'"
            ).fetchone()
            edge_count = con.execute("SELECT COUNT(*) FROM ac_skg_edges").fetchone()[0]
            version_count_after_failure = con.execute(
                "SELECT COUNT(*) FROM ac_skg_versions"
            ).fetchone()[0]
        finally:
            con.close()

    assert first["updated_work_ids"] == ["W1"]
    assert first["version_id"] == 2
    assert repeated["version_id"] is None
    assert repeated["replayed_work_ids"] == []
    assert article == (True, 2)
    assert edge_count == 0
    assert version_count_before_failure == version_count_after_failure == 1
