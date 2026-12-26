from __future__ import annotations

import sys
import types
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import numpy as np
import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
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
from polisyos.data_forge.read_api.academic import (
    ScholarKnowledgeStore,
    load_academic_vector_search_selection,
)
from polisyos.scientist.methods.discovery.prior_miner import PriorMiner, PriorMinerConfig
from polisyos.scientist.methods.discovery.priors import (
    GraphPriorBundle,
    PriorEdge,
    PriorKnowledgeBundle,
    PriorKnowledgeSupport,
    load_prior_knowledge_bundle,
    persist_prior_knowledge_bundle,
)
from polisyos.scientist.methods.search.readiness import (
    _resolve_evidence_depth,
    _resolve_evidence_support_summary,
)
from polisyos.scientist.orchestration.engine.skg_snapshot import retain_prepared_skg_read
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


def _prepare_study_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path]:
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
    return db_path, index_dir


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


def _mine_bound_prior(
    db_path: Path,
    index_dir: Path,
    *,
    cas: FileSystemCAS,
    query_vector: np.ndarray,
    search_selection_ref: ArtifactRef | None = None,
) -> tuple[PriorKnowledgeBundle, str, ArtifactRef, ArtifactRef]:
    prepared = SKGQuery.prepare_read(db_path=db_path, index_dir=index_dir)
    try:
        source_snapshot_ref = retain_prepared_skg_read(cas, prepared)
        if search_selection_ref is None:
            search = ScholarKnowledgeStore(db_path, index_dir)
            try:
                search_selection_ref = search.record_works_by_vector_search(
                    query_vector,
                    prepared_read=prepared,
                    source_snapshot_artifact_ref=source_snapshot_ref,
                    artifact_store=cas,
                    top_k=1,
                    min_similarity=0.9,
                )
            finally:
                search.close()
        bundle = PriorMiner(
            config=PriorMinerConfig(
                academic_db_path=str(db_path),
                academic_index_dir=str(index_dir),
                support_mode="exact",
            )
        ).mine(
            _prior_request(),
            prepared_read=prepared,
            search_selection_ref=search_selection_ref,
            search_store=cas,
        )
        assert bundle.skg_snapshot_ref == prepared.source_snapshot_ref
        assert prepared.source_generation_matches()
        return bundle, prepared.source_snapshot_sha256, search_selection_ref, source_snapshot_ref
    finally:
        prepared.close()


def test_local_hnsw_study_identity_reaches_prior_consumer_and_withdrawal_removes_support(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_path, index_dir = _prepare_study_index(tmp_path, monkeypatch)

    search_cas = FileSystemCAS(tmp_path / "search-cas", ownership_enforced=False)
    initial_prior, initial_source_sha256, initial_search_ref, initial_snapshot_ref = (
        _mine_bound_prior(
            db_path,
            index_dir,
            cas=search_cas,
            query_vector=np.asarray([1.0, 0.0], dtype=np.float32),
        )
    )
    assert initial_prior.status == "degraded"
    assert initial_prior.unresolved_edges == ["tax_rate->employment"]
    assert initial_prior.source_statuses["academic"].status.value == "available"
    assert initial_prior.skg_snapshot_ref is not None
    assert initial_prior.provenance_refs == [
        initial_prior.skg_snapshot_ref,
        str(initial_search_ref.artifact_id),
    ]
    assert initial_prior.schema_version == "1.2"
    assert initial_prior.warnings == ["academic_search_subset_edge_summary_not_reconciled"]
    initial_support = initial_prior.support_rows[0]
    initial_selection = load_academic_vector_search_selection(search_cas, initial_search_ref)
    assert [work.id for work in initial_selection.results] == ["W1"]
    assert len(initial_selection.query_vector_sha256) == 64
    assert len(initial_selection.embedding_generation_inventory_sha256) == 64
    search_manifest = search_cas.get_manifest(initial_search_ref)
    assert (
        input_ref_from_artifact_ref(
            initial_snapshot_ref,
            role="source_snapshot",
        )
        in search_manifest.inputs
    )
    assert initial_support.article_refs == ["W1"]
    assert initial_support.n_articles == 1
    assert initial_support.confidence is None
    assert initial_support.quality_signals == {}
    assert initial_support.direction == "not_established"
    for misleading in (
        {"direction": "positive"},
        {"quality_signals": {"strength": "rct"}},
        {"n_articles": 2},
        {"article_refs": ["W1", "W1"]},
    ):
        with pytest.raises(
            ValueError, match="unreconciled_search_subset_cannot_forward_edge_summary_evidence"
        ):
            PriorKnowledgeSupport.model_validate({**initial_support.model_dump(), **misleading})
    assert initial_support.confidence_status.value == "not_established"
    assert initial_support.evidence_strength is None
    assert initial_support.evidence_strength_status.value == "not_established"
    assert initial_support.support_scope == "hnsw_selected_subset_unreconciled"
    assert initial_support.independence_status == "not_established"
    assert initial_support.metadata["independence_status"] == "not_established"
    assert initial_support.metadata["edge_completeness_status"] == (
        "not_established_for_search_subset"
    )
    assert initial_support.metadata["confidence_recomputed_for_search_subset"] is False
    forged_support = initial_support.model_dump(mode="json")
    forged_support["confidence"] = 0.9
    forged_support["confidence_status"] = "candidate"
    forged_support["evidence_strength"] = "rct"
    forged_support["evidence_strength_status"] = "candidate"
    forged_support["independence_status"] = "independently_reconciled"
    forged_support["metadata"]["independence_status"] = "independently_reconciled"
    with pytest.raises(
        ValueError,
        match="unreconciled_search_subset_cannot_forward_edge_summary_evidence",
    ):
        PriorKnowledgeSupport.model_validate(forged_support)

    prior_ref = persist_prior_knowledge_bundle(search_cas, initial_prior)
    for misleading in ({"src": "other"}, {"quality_signals": {"rct": True}}, {"n_articles": 2}):
        altered = initial_support.model_copy(update=misleading)
        with pytest.raises(ValueError, match="prior_search_selection_support_projection_mismatch"):
            persist_prior_knowledge_bundle(
                search_cas, initial_prior.model_copy(update={"support_rows": [altered]})
            )
    for field in ("evidence_strength_scope", "edge_completeness_status", "independence_status"):
        altered = initial_support.model_copy(
            update={"metadata": {**initial_support.metadata, field: "verified"}}
        )
        with pytest.raises(ValueError, match="prior_search_selection_support_projection_mismatch"):
            persist_prior_knowledge_bundle(
                search_cas, initial_prior.model_copy(update={"support_rows": [altered]})
            )
    prior_manifest = search_cas.get_manifest(prior_ref)
    assert (
        input_ref_from_artifact_ref(
            initial_search_ref,
            role="academic_search_selection",
        )
        in prior_manifest.inputs
    )
    assert load_prior_knowledge_bundle(search_cas, prior_ref) == initial_prior
    detached = dict(initial_prior.metadata)
    del detached["search_selection_ref"]
    with pytest.raises(ValueError, match="prior_search_selection_ref_missing"):
        persist_prior_knowledge_bundle(
            search_cas, initial_prior.model_copy(update={"metadata": detached})
        )
    for change in (
        {"unresolved_edges": []},
        {"status": "ok"},
        {"metadata": {**initial_prior.metadata, "search_selection_generation_id": "other"}},
    ):
        with pytest.raises(ValueError, match="prior_search_selection_basis_mismatch"):
            persist_prior_knowledge_bundle(search_cas, initial_prior.model_copy(update=change))

    reread_prior, _, reread_search_ref, reread_snapshot_ref = _mine_bound_prior(
        db_path,
        index_dir,
        cas=search_cas,
        query_vector=np.asarray([1.0, 0.0], dtype=np.float32),
        search_selection_ref=initial_search_ref,
    )
    assert reread_search_ref == initial_search_ref
    assert reread_snapshot_ref == initial_snapshot_ref
    assert reread_prior.support_rows == initial_prior.support_rows

    neighbor_prior, _, neighbor_search_ref, _ = _mine_bound_prior(
        db_path,
        index_dir,
        cas=search_cas,
        query_vector=np.asarray([0.0, 1.0], dtype=np.float32),
    )
    neighbor_selection = load_academic_vector_search_selection(search_cas, neighbor_search_ref)
    assert [work.id for work in neighbor_selection.results] == ["W2"]
    assert neighbor_prior.support_rows[0].article_refs == ["W2"]
    assert neighbor_prior.support_rows != initial_prior.support_rows
    assert (
        neighbor_prior.metadata["search_selection_query_vector_sha256"]
        != (initial_prior.metadata["search_selection_query_vector_sha256"])
    )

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
    status_cas = FileSystemCAS(config.claim_adjudication_cas_root)
    input_ref = produce_claim_adjudication_input(config, store=status_cas)
    active_ref = replay_claim_adjudication_input_at(
        status_cas, input_ref, effective_at=datetime(2024, 6, 1, tzinfo=UTC)
    )
    retracted_ref = replay_claim_adjudication_input_at(
        status_cas, input_ref, effective_at=datetime(2025, 3, 1, tzinfo=UTC)
    )

    retracted_manifest = status_cas.get_manifest(retracted_ref)
    missing_status_link_ref = status_cas.put_json(
        load_core_json_artifact(status_cas, retracted_ref),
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
            apply_claim_adjudication_status_replay_to_skg(
                connection,
                status_cas,
                missing_status_link_ref,
            )
        untouched = connection.execute(
            "SELECT retracted FROM ac_skg_articles WHERE openalex_id = 'W1'"
        ).fetchone()
        report = apply_claim_adjudication_status_replay_to_skg(
            connection,
            status_cas,
            retracted_ref,
        )
        with pytest.raises(ValueError, match="publication status replay stale for work: W1"):
            apply_claim_adjudication_status_replay_to_skg(connection, status_cas, active_ref)

    assert untouched == (False,)
    assert report["updated_work_ids"] == ["W1"]
    with pytest.raises(ValueError, match="academic_search_selection_source_snapshot_mismatch"):
        _mine_bound_prior(
            db_path,
            index_dir,
            cas=search_cas,
            query_vector=np.asarray([1.0, 0.0], dtype=np.float32),
            search_selection_ref=initial_search_ref,
        )

    retracted_prior, retracted_source_sha256, retracted_search_ref, _ = _mine_bound_prior(
        db_path,
        index_dir,
        cas=search_cas,
        query_vector=np.asarray([1.0, 0.0], dtype=np.float32),
    )
    assert retracted_prior.status == "degraded"
    assert retracted_prior.source_statuses["academic"].status.value == "available"
    assert retracted_prior.skg_snapshot_ref != initial_prior.skg_snapshot_ref
    assert retracted_source_sha256 != initial_source_sha256
    assert retracted_prior.support_rows == []
    assert retracted_prior.unresolved_edges == ["tax_rate->employment"]
    assert retracted_prior.warnings == ["academic_search_selection_no_prior_overlap"]
    assert [
        work.id
        for work in load_academic_vector_search_selection(
            search_cas,
            retracted_search_ref,
        ).results
    ] == ["W1"]

    current_neighbor_prior, _, current_neighbor_ref, _ = _mine_bound_prior(
        db_path,
        index_dir,
        cas=search_cas,
        query_vector=np.asarray([0.0, 1.0], dtype=np.float32),
    )
    assert current_neighbor_prior.status == "degraded"
    assert current_neighbor_prior.unresolved_edges == ["tax_rate->employment"]
    assert current_neighbor_prior.support_rows[0].article_refs == ["W2"]
    neighbor_support = current_neighbor_prior.support_rows[0]
    assert neighbor_support.confidence is None
    assert neighbor_support.confidence_status.value == "not_established"
    assert neighbor_support.evidence_strength is None
    assert neighbor_support.evidence_strength_status.value == "not_established"
    assert neighbor_support.support_scope == "hnsw_selected_subset_unreconciled"
    assert current_neighbor_prior.support_rows[0].metadata["independence_status"] == (
        "not_established"
    )
    for readiness_bundle in (
        current_neighbor_prior,
        current_neighbor_prior.model_copy(update={"warnings": []}),
    ):
        for requested_depth in ("meta_analytic", "replicated"):
            actual_depth = _resolve_evidence_depth(
                types.SimpleNamespace(metadata={"evidence_depth": requested_depth}),
                None,
                prior_knowledge_bundle=readiness_bundle,
                evidence_support_summary=_resolve_evidence_support_summary(
                    readiness_bundle,
                    explicit_summary=None,
                ),
            )
            assert actual_depth == "single_study"
    assert [
        work.id
        for work in load_academic_vector_search_selection(
            search_cas,
            current_neighbor_ref,
        ).results
    ] == ["W2"]
