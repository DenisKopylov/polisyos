from __future__ import annotations

import sys
import types
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import numpy as np
import pytest

from polisyos.core.artifacts import FileSystemCAS, load_core_json_artifact
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon.canon_json import CanonSpec
from polisyos.data_forge.domains.academic.batch.claim_adjudicator import (
    apply_claim_adjudication_status_replay_to_skg,
    produce_claim_adjudication_input,
    replay_claim_adjudication_input_at,
)
from polisyos.data_forge.domains.academic.batch.config import AcademicBatchConfig
from polisyos.data_forge.domains.academic.batch.embedder import build_hnsw_index
from polisyos.data_forge.domains.academic.batch.graph_builder import _init_schema
from polisyos.data_forge.domains.academic.knowledge.skg_query import SKGQuery
from polisyos.data_forge.domains.academic.knowledge.skg_store import ensure_skg_schema
from polisyos.data_forge.domains.academic.knowledge.store import ScholarKnowledgeStore
from polisyos.scientist.methods.discovery.prior_miner import PriorMiner, PriorMinerConfig
from polisyos.scientist.methods.discovery.priors import (
    GraphPriorBundle,
    PriorEdge,
    PriorKnowledgeBundle,
)
from tests.unit.data_forge.domains.academic.batch.test_admitted_claim_adjudication_consumers import (
    _fixture_article,
    _write_jsonl,
)

pytestmark = pytest.mark.integration


class _StudyEncoder:
    def __init__(self, model: str, device: str | None = None) -> None:
        del model, device

    def encode(self, texts: list[str], **_kwargs: object) -> np.ndarray:
        return np.asarray(
            [[1.0, 0.0] if "Policy trial" in text else [0.0, 1.0] for text in texts],
            dtype=np.float32,
        )


def _prior_request() -> GraphPriorBundle:
    return GraphPriorBundle(
        required_edges=[
            PriorEdge(
                edge_key="tax_rate->employment",
                src="tax_rate",
                dst="employment",
                presence_confidence=0.9,
                orientation_confidence=0.85,
                provenance_refs=["fixture:grounded-tax-employment-edge"],
            )
        ]
    )


def _mine_bound_prior(db_path: Path, index_dir: Path) -> tuple[PriorKnowledgeBundle, str]:
    prepared = SKGQuery.prepare_read(db_path=db_path, index_dir=index_dir)
    try:
        bundle = PriorMiner(
            config=PriorMinerConfig(
                academic_db_path=str(db_path),
                academic_index_dir=str(index_dir),
                support_mode="exact",
            )
        ).mine(_prior_request(), prepared_read=prepared)
        assert bundle.skg_snapshot_ref == prepared.source_snapshot_ref
        assert prepared.source_generation_matches()
        return bundle, prepared.source_snapshot_sha256
    finally:
        prepared.close()


def test_local_hnsw_study_identity_reaches_prior_consumer_and_withdrawal_removes_support(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "academic.duckdb"
    index_dir = tmp_path / "academic-index"
    with duckdb.connect(str(db_path)) as connection:
        _init_schema(connection)
        ensure_skg_schema(connection)
        connection.executemany(
            "INSERT INTO ac_works (id, title, abstract) VALUES (?, ?, ?)",
            [
                ("W1", "Policy trial", "Randomized policy study."),
                ("W2", "Neighbor study", "Separate observational study."),
            ],
        )
        connection.execute(
            "INSERT INTO ac_skg_versions VALUES (1, '2024-01-01 00:00:00', 2, 1, 2, 'baseline')"
        )
        connection.executemany(
            "INSERT INTO ac_skg_articles (openalex_id, title, extraction_json, retracted, skg_version) "
            "VALUES (?, ?, '{}', FALSE, 1)",
            [("W1", "Policy trial"), ("W2", "Neighbor study")],
        )
        connection.execute(
            "INSERT INTO ac_skg_edges "
            "(edge_id, src, dst, direction, n_articles, article_refs, evidence_strength, confidence) "
            "VALUES ('edge-1', 'tax_rate', 'employment', 'negative', 2, '[\"W1\",\"W2\"]', 'rct', 0.9)"
        )
        connection.executemany(
            "INSERT INTO ac_skg_edge_evidence "
            "(edge_id, claim_id, openalex_id, src, dst, direction, evidence_strength, confidence, skg_version) "
            "VALUES ('edge-1', ?, ?, 'tax_rate', 'employment', 'negative', ?, ?, 1)",
            [("c-1", "W1", "rct", 0.9), ("c-2", "W2", "observational", 0.6)],
        )

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=_StudyEncoder),
    )
    assert build_hnsw_index(
        db_path=db_path,
        index_dir=index_dir,
        embedding_model="study-fixture",
        embedding_dimension=2,
        embedding_device="cpu",
    ) == (2, 2)

    search = ScholarKnowledgeStore(db_path, index_dir)
    try:
        searched = search.search_works_by_vector(
            np.asarray([1.0, 0.0], dtype=np.float32), top_k=1, min_similarity=0.9
        )
        assert search.vector_index_refusal_reason is None
    finally:
        search.close()
    assert [work.id for work in searched] == ["W1"]

    initial_prior, initial_source_sha256 = _mine_bound_prior(db_path, index_dir)
    assert initial_prior.status == "ok"
    assert initial_prior.source_statuses["academic"].status.value == "available"
    assert initial_prior.skg_snapshot_ref is not None
    assert initial_prior.provenance_refs == [initial_prior.skg_snapshot_ref]
    initial_support = initial_prior.support_rows[0]
    assert searched[0].id in initial_support.article_refs
    assert initial_support.article_refs == ["W1", "W2"]
    assert initial_support.n_articles == 2
    assert initial_support.metadata["independence_status"] == "not_established"

    config = AcademicBatchConfig(snapshot_root=tmp_path / "status-replay")
    w1 = _fixture_article()
    w2 = w1.model_copy(
        update={
            "openalex_id": "W2",
            "title": "Neighbor study",
            "causal_claims": [w1.causal_claims[0].model_copy(update={"claim_id": "c-2"})],
        }
    )
    config.article_extraction_results_path.parent.mkdir(parents=True, exist_ok=True)
    config.article_extraction_results_path.write_text(
        w1.model_dump_json() + "\n" + w2.model_dump_json() + "\n", encoding="utf-8"
    )
    _write_jsonl(
        config.merged_records_path,
        [
            {
                "id": "W1",
                "publication_status_events": [
                    {
                        "event_id": "w1-active",
                        "event_type": "active",
                        "effective_at": "2024-01-01T00:00:00Z",
                        "source_ref": "sha256:" + "a" * 64,
                    },
                    {
                        "event_id": "w1-retracted",
                        "event_type": "retraction",
                        "effective_at": "2025-01-01T00:00:00Z",
                        "source_ref": "sha256:" + "b" * 64,
                    },
                ],
            },
            {
                "id": "W2",
                "publication_status_events": [
                    {
                        "event_id": "w2-active",
                        "event_type": "active",
                        "effective_at": "2024-01-01T00:00:00Z",
                        "source_ref": "sha256:" + "c" * 64,
                    }
                ],
            },
        ],
    )
    cas = FileSystemCAS(config.claim_adjudication_cas_root)
    input_ref = produce_claim_adjudication_input(config, store=cas)
    active_ref = replay_claim_adjudication_input_at(
        cas, input_ref, effective_at=datetime(2024, 6, 1, tzinfo=UTC)
    )
    retracted_ref = replay_claim_adjudication_input_at(
        cas, input_ref, effective_at=datetime(2025, 3, 1, tzinfo=UTC)
    )

    retracted_manifest = cas.get_manifest(retracted_ref)
    missing_status_link_ref = cas.put_json(
        load_core_json_artifact(cas, retracted_ref),
        ArtifactWriteOptions(
            kind=retracted_manifest.kind,
            media_type=retracted_manifest.media_type,
            schema=retracted_manifest.artifact_schema,
            producer=retracted_manifest.producer,
            inputs=[retracted_manifest.inputs[0]],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )

    with duckdb.connect(str(db_path)) as connection:
        with pytest.raises(ValueError, match="status replay lineage mismatch"):
            apply_claim_adjudication_status_replay_to_skg(connection, cas, missing_status_link_ref)
        untouched = connection.execute(
            "SELECT retracted FROM ac_skg_articles WHERE openalex_id = 'W1'"
        ).fetchone()
        report = apply_claim_adjudication_status_replay_to_skg(connection, cas, retracted_ref)
        with pytest.raises(ValueError, match="publication status replay stale for work: W1"):
            apply_claim_adjudication_status_replay_to_skg(connection, cas, active_ref)

    assert untouched == (False,)
    assert report["updated_work_ids"] == ["W1"]
    retracted_prior, retracted_source_sha256 = _mine_bound_prior(db_path, index_dir)
    assert retracted_prior.status == "ok"
    assert retracted_prior.source_statuses["academic"].status.value == "available"
    assert retracted_prior.skg_snapshot_ref != initial_prior.skg_snapshot_ref
    assert retracted_source_sha256 != initial_source_sha256
    retracted_support = retracted_prior.support_rows[0]
    assert retracted_support.article_refs == ["W2"]
    assert retracted_support.n_articles == 1
    assert retracted_support.metadata["independence_status"] == "not_established"
