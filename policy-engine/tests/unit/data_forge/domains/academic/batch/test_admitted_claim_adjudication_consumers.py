from __future__ import annotations

import json

import duckdb
import pytest

from polisyos.core.artifacts import ArtifactID, ArtifactRef
from polisyos.core.artifacts.manifest import InputRef, ProducerInfo, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon.canon_json import CanonSpec, from_canonical_bytes
from polisyos.data_forge.domains.academic.batch.admitted_claim_adjudications import (
    load_verified_claim_adjudication_rows,
)
from polisyos.data_forge.domains.academic.batch.claim_adjudication_verifier import (
    selected_artifact_ref_for_input,
)
from polisyos.data_forge.domains.academic.batch.claim_adjudicator import (
    _input_items,
    apply_claim_adjudication_status_replay_to_skg,
    materialize_claim_adjudication_result,
    produce_claim_adjudication_input,
    read_claim_adjudication_status_replay,
    replay_claim_adjudication_input_at,
    validate_claim_adjudication_input_batch,
)
from polisyos.data_forge.domains.academic.batch.config import AcademicBatchConfig
from polisyos.data_forge.domains.academic.batch.conflict_resolve import run_conflict_resolve
from polisyos.data_forge.domains.academic.batch.graph_builder import (
    build_graph,
    run_graph_load,
)
from polisyos.data_forge.domains.academic.knowledge.search import ScholarKnowledgeGraph
from polisyos.data_forge.domains.academic.knowledge.skg_store import ensure_skg_schema
from polisyos.data_forge.domains.academic.knowledge.types import (
    WorkRecord,
)
from polisyos.ir.analytics.literature import (
    AdmittedClaimAdjudicationBatch,
    ArticleExtractionResult,
    CausalClaim,
    CausalDirection,
    ClaimExplicitness,
    ClaimType,
    DesignFamily,
    EvidenceSpan,
)
from polisyos.scientist.methods.autotune import (
    ChampionRegistry,
)
from tests._helpers.academic_claim_evidence import (
    evidence_fixture,
    persist_batch,
    selected_manifest_view,
)


def _write_jsonl(path, rows) -> None:  # type: ignore[no-untyped-def]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )


def _fixture_article() -> ArticleExtractionResult:
    return ArticleExtractionResult(
        openalex_id="W1",
        title="Policy trial",
        methodology="randomized trial",
        causal_claims=[
            CausalClaim(
                claim_id="c-1",
                source_basis="fulltext",
                claim_extraction_confidence=0.9,
                cause_variable="tax_rate",
                effect_variable="employment",
                direction=CausalDirection.NEGATIVE,
                claim_text="Higher tax rates reduce employment.",
                claim_type=ClaimType.CAUSAL_ASSERTION,
                claim_explicitness=ClaimExplicitness.EXPLICIT,
                design_family_hint=DesignFamily.RCT,
                supporting_spans=[EvidenceSpan(text="Employment fell.")],
                method_spans=[EvidenceSpan(text="Random assignment was used.")],
            )
        ],
        extraction_model="extractor-v1",
        extraction_timestamp="2026-08-27T00:00:00+00:00",
        extraction_confidence=0.9,
    )


def _current_subject() -> dict[str, object]:
    return _input_items([_fixture_article()], retracted_ids=set())[0].model_dump(mode="json")


def _receipt(
    config: AcademicBatchConfig,
    *,
    publishable: bool,
) -> tuple[FileSystemCAS, str, object]:
    article = _fixture_article()
    config.article_extraction_results_path.parent.mkdir(parents=True, exist_ok=True)
    config.article_extraction_results_path.write_text(
        article.model_dump_json() + "\n",
        encoding="utf-8",
    )
    _write_jsonl(config.merged_records_path, [{"id": article.openalex_id, "is_retracted": False}])
    store = FileSystemCAS(config.claim_adjudication_cas_root)
    raw_ref = produce_claim_adjudication_input(config, store=store)
    registry = ChampionRegistry(root=config.claim_adjudication_registry_root, store=store)
    evidence = evidence_fixture(
        store, registry, config.claim_adjudication_registry_root, raw_ref, positive=publishable
    )
    result_ref = persist_batch(evidence)
    selected_edges = {
        edge.role: selected_artifact_ref_for_input(store, edge)
        for edge in store.get_manifest(result_ref).inputs
    }
    assert set(selected_edges) == {
        "raw_input",
        "candidate",
        "evaluation",
        "evaluation_receipt",
        "execution_receipt",
        "benchmark_suite",
    }
    assert selected_edges["benchmark_suite"] == evidence.suite_ref
    assert selected_edges["candidate"] == evidence.candidate_ref
    assert selected_edges["evaluation"] == evidence.evaluation_ref
    materialize_claim_adjudication_result(
        config, result_ref, store=store, verifier=evidence.verifier
    )
    return store, str(result_ref.artifact_id), evidence.verifier


def _work_record() -> WorkRecord:
    from polisyos.data_forge.domains.academic.batch.article_extractor import _to_work_record

    return _to_work_record(
        result=_fixture_article(),
        raw_work={},
        topic_ids=[],
        topic_display_names=[],
        run_id="test",
        pass_name="fulltext",  # noqa: S106 - pipeline stage name, not a credential.
    )


def test_verified_receipt_drives_graph_and_conflict_consumers(tmp_path) -> None:
    config = AcademicBatchConfig(snapshot_root=tmp_path / "snap")
    _, _, verifier = _receipt(config, publishable=True)
    admitted_rows = load_verified_claim_adjudication_rows(config, verifier=verifier)

    stats = build_graph(
        records=iter([_work_record()]),
        db_path=config.db_path,
        admitted_claim_adjudications=admitted_rows,
    )
    assert stats.claims == 1

    from polisyos.data_forge.domains.academic.batch._resolve_extract_transformers import (
        _to_claim_row,
    )

    article = _fixture_article()
    _write_jsonl(
        config.raw_claim_candidates_final_path,
        [_to_claim_row(article, article.causal_claims[0], topic_ids=[], topic_display_names=[])],
    )
    run_conflict_resolve(config, verifier=verifier)
    claim_set = json.loads(config.claim_sets_path.read_text(encoding="utf-8").splitlines()[0])
    assert claim_set["publishable_claims"] == 1


def test_constant_receipt_rejects_false_to_true_projection_flip_in_both_consumers(
    tmp_path,
) -> None:
    config = AcademicBatchConfig(snapshot_root=tmp_path / "snap")
    _, receipt_id, verifier = _receipt(config, publishable=False)
    rows = [
        json.loads(line)
        for line in config.claim_adjudications_path.read_text(encoding="utf-8").splitlines()
    ]
    assert rows[0]["publishable_edge"] is False
    rows[0]["publishable_edge"] = True
    _write_jsonl(config.claim_adjudications_path, rows)
    pointer_before = config.claim_adjudication_result_ref_path.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="projection differs from receipt"):
        run_conflict_resolve(config, verifier=verifier)
    with pytest.raises(ValueError, match="projection differs from receipt"):
        run_graph_load(config, verifier=verifier)

    pointer_after = config.claim_adjudication_result_ref_path.read_text(encoding="utf-8")
    assert pointer_after == pointer_before
    assert receipt_id in pointer_after


def test_invalid_replacement_receipt_cannot_erase_existing_admitted_pointer(
    tmp_path,
) -> None:
    config = AcademicBatchConfig(snapshot_root=tmp_path / "snap")
    store, receipt_id, _verifier = _receipt(config, publishable=True)
    pointer_before = config.claim_adjudication_result_ref_path.read_text(encoding="utf-8")
    batch = AdmittedClaimAdjudicationBatch.model_validate(
        from_canonical_bytes(store.get_bytes(ArtifactID(receipt_id)))
    )
    invalid_ref = store.put_json(
        batch.model_copy(update={"champion_pointer_sha256": "b" * 64}),
        ArtifactWriteOptions(
            kind="scientist.claim_adjudication.admitted_batch",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.ir.analytics.literature.AdmittedClaimAdjudicationBatch",
                version="1.0",
            ),
            producer=ProducerInfo(
                component="polisyos.scientist.methods.autotune.claim_adjudication_runtime",
                version="1.0",
            ),
            inputs=[
                InputRef(artifact_id=ArtifactID(batch.raw_input_ref), role="raw_input"),
                InputRef(artifact_id=ArtifactID(batch.candidate_ref), role="candidate"),
                InputRef(artifact_id=ArtifactID(batch.candidate_ref), role="candidate"),
                InputRef(artifact_id=ArtifactID(batch.evaluation_ref), role="evaluation"),
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )

    with pytest.raises(ValueError, match="duplicate roles"):
        materialize_claim_adjudication_result(config, invalid_ref, store=store)

    assert config.claim_adjudication_result_ref_path.read_text(encoding="utf-8") == pointer_before
    assert ArtifactRef.model_validate_json(pointer_before).artifact_id == ArtifactID(receipt_id)


def test_fresh_consumer_rejects_same_id_candidate_with_other_selected_profile(tmp_path):
    """The immutable result manifest must preserve the exact candidate view."""
    config = AcademicBatchConfig(snapshot_root=tmp_path / "snap")
    store = FileSystemCAS(config.claim_adjudication_cas_root)
    registry = ChampionRegistry(root=config.claim_adjudication_registry_root, store=store)
    article = _fixture_article()
    config.article_extraction_results_path.parent.mkdir(parents=True, exist_ok=True)
    config.article_extraction_results_path.write_text(
        article.model_dump_json() + "\n", encoding="utf-8"
    )
    _write_jsonl(config.merged_records_path, [{"id": article.openalex_id, "is_retracted": False}])
    raw_ref = produce_claim_adjudication_input(config, store=store)
    evidence = evidence_fixture(store, registry, config.claim_adjudication_registry_root, raw_ref)
    good = persist_batch(evidence)
    alternate = selected_manifest_view(
        store,
        evidence.candidate_ref,
        warning_code="tests.claim_adjudication.alternate-result-candidate-view",
    )
    bad = persist_batch(evidence, candidate_ref=alternate)
    assert bad.artifact_id == good.artifact_id
    assert bad.manifest_profile_sha256 != good.manifest_profile_sha256
    with pytest.raises(ValueError, match=r"execution_receipt_binding_mismatch"):
        materialize_claim_adjudication_result(config, bad, store=store, verifier=evidence.verifier)
    assert not config.claim_adjudication_result_ref_path.exists()


def test_claim_adjudication_refuses_missing_publication_status(tmp_path) -> None:
    config = AcademicBatchConfig(snapshot_root=tmp_path / "snap")
    article = _fixture_article()
    config.article_extraction_results_path.parent.mkdir(parents=True, exist_ok=True)
    config.article_extraction_results_path.write_text(
        article.model_dump_json() + "\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="publication status unavailable"):
        produce_claim_adjudication_input(config)

    assert not config.claim_adjudication_input_ref_path.exists()


def test_claim_adjudication_replay_keeps_review_status_unknown_until_reinstatement(
    tmp_path,
) -> None:
    config = AcademicBatchConfig(snapshot_root=tmp_path / "snap")
    article = _fixture_article()
    config.article_extraction_results_path.parent.mkdir(parents=True, exist_ok=True)
    config.article_extraction_results_path.write_text(
        article.model_dump_json() + "\n", encoding="utf-8"
    )
    store = FileSystemCAS(config.claim_adjudication_cas_root)
    status_events = [
        {
            "event_id": "status-retraction-1",
            "event_type": "retraction",
            "effective_at": "2025-01-01T00:00:00Z",
            "source_ref": "sha256:" + "a" * 64,
        },
        {
            "event_id": "status-concern-1",
            "event_type": "expression_of_concern",
            "effective_at": "2025-02-01T00:00:00Z",
            "source_ref": "sha256:" + "b" * 64,
        },
    ]
    _write_jsonl(
        config.merged_records_path,
        [{"id": article.openalex_id, "publication_status_events": status_events}],
    )
    uncertain_ref = produce_claim_adjudication_input(config, store=store)
    uncertain = validate_claim_adjudication_input_batch(store, uncertain_ref)
    assert uncertain.items == []

    status_events.append(
        {
            "event_id": "status-reinstatement-1",
            "event_type": "reinstatement",
            "effective_at": "2025-03-01T00:00:00Z",
            "source_ref": "sha256:" + "c" * 64,
        }
    )
    _write_jsonl(
        config.merged_records_path,
        [{"id": article.openalex_id, "publication_status_events": status_events}],
    )
    reinstated_ref = produce_claim_adjudication_input(config, store=store)
    reinstated = validate_claim_adjudication_input_batch(store, reinstated_ref)
    assert [item.openalex_id for item in reinstated.items] == [article.openalex_id]
    assert uncertain_ref.artifact_id != reinstated_ref.artifact_id


def test_claim_adjudication_replays_retained_status_events_at_a_scoped_time(tmp_path) -> None:
    from datetime import UTC, datetime

    from polisyos.core.artifacts import load_core_json_artifact

    config = AcademicBatchConfig(snapshot_root=tmp_path / "snap")
    affected = _fixture_article()
    sibling = affected.model_copy(
        update={
            "openalex_id": "W2",
            "title": "Unaffected sibling",
            "causal_claims": [affected.causal_claims[0].model_copy(update={"claim_id": "c-2"})],
        }
    )
    config.article_extraction_results_path.parent.mkdir(parents=True, exist_ok=True)
    config.article_extraction_results_path.write_text(
        affected.model_dump_json() + "\n" + sibling.model_dump_json() + "\n", encoding="utf-8"
    )
    active_event = {
        "event_type": "active",
        "effective_at": "2024-01-01T00:00:00Z",
        "source_ref": "sha256:" + "a" * 64,
    }
    status_rows = [
        {
            "id": "W1",
            "publication_status_events": [
                {**active_event, "event_id": "w1-active"},
                {
                    "event_id": "w1-retracted",
                    "event_type": "retraction",
                    "effective_at": "2025-01-01T00:00:00Z",
                    "source_ref": "sha256:" + "b" * 64,
                },
                {
                    "event_id": "w1-corrected",
                    "event_type": "correction",
                    "effective_at": "2025-02-01T00:00:00Z",
                    "source_ref": "sha256:" + "c" * 64,
                },
                {
                    "event_id": "w1-concern",
                    "event_type": "expression_of_concern",
                    "effective_at": "2025-02-15T00:00:00Z",
                    "source_ref": "sha256:" + "d" * 64,
                },
                {
                    "event_id": "w1-reinstated",
                    "event_type": "reinstatement",
                    "effective_at": "2025-03-01T00:00:00Z",
                    "source_ref": "sha256:" + "e" * 64,
                },
            ],
        },
        {"id": "W2", "publication_status_events": [{**active_event, "event_id": "w2-active"}]},
    ]
    _write_jsonl(config.merged_records_path, status_rows)
    store = FileSystemCAS(config.claim_adjudication_cas_root)
    current_ref = produce_claim_adjudication_input(config, store=store)
    assert {
        item.openalex_id
        for item in validate_claim_adjudication_input_batch(store, current_ref).items
    } == {"W1", "W2"}

    def replay(date: datetime):
        ref = replay_claim_adjudication_input_at(store, current_ref, effective_at=date)
        return ref, read_claim_adjudication_status_replay(store, ref)

    active_ref, active = replay(datetime(2024, 6, 1, tzinfo=UTC))
    retracted_ref, retracted = replay(datetime(2025, 1, 15, tzinfo=UTC))
    corrected_ref, corrected = replay(datetime(2025, 2, 5, tzinfo=UTC))
    uncertain_ref, uncertain = replay(datetime(2025, 2, 20, tzinfo=UTC))
    reinstated_ref, reinstated = replay(datetime(2025, 4, 1, tzinfo=UTC))
    assert {item.openalex_id for item in active.items} == {"W1", "W2"}
    assert retracted.schema_version == "1.0"
    assert {item.openalex_id for item in retracted.items} == {"W2"}
    assert {item.openalex_id for item in corrected.items} == {"W2"}
    assert {item.openalex_id for item in uncertain.items} == {"W2"}
    assert {item.openalex_id for item in reinstated.items} == {"W1", "W2"}

    alternate_status_rows = [dict(row) for row in status_rows]
    alternate_status_rows[0] = {
        **alternate_status_rows[0],
        "capture_revision": "independent-capture",
    }
    _write_jsonl(config.merged_records_path, alternate_status_rows)
    alternate_current_ref = produce_claim_adjudication_input(config, store=store)
    equal_time_conflict_ref = replay_claim_adjudication_input_at(
        store,
        alternate_current_ref,
        effective_at=datetime(2025, 1, 15, tzinfo=UTC),
    )
    assert equal_time_conflict_ref != retracted_ref

    historical_manifest = store.get_manifest(retracted_ref)
    missing_status_link_ref = store.put_json(
        load_core_json_artifact(store, retracted_ref),
        ArtifactWriteOptions(
            kind=historical_manifest.kind,
            media_type=historical_manifest.media_type,
            schema=historical_manifest.artifact_schema,
            producer=historical_manifest.producer,
            inputs=[historical_manifest.inputs[0]],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    wrong_schema_ref = store.put_json(
        load_core_json_artifact(store, retracted_ref),
        ArtifactWriteOptions(
            kind=historical_manifest.kind,
            media_type=historical_manifest.media_type,
            schema=SchemaInfo(
                name="polisyos.data_forge.academic.UnrelatedStatusReplay",
                version="1.0",
            ),
            producer=historical_manifest.producer,
            inputs=historical_manifest.inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )

    skg_path = tmp_path / "scoped-skg.duckdb"
    with duckdb.connect(str(skg_path)) as skg_conn:
        ensure_skg_schema(skg_conn)
        skg_conn.execute(
            """
            INSERT INTO ac_skg_articles(
                openalex_id, title, year, extraction_json, context_json, retracted, skg_version
            ) VALUES
                ('W1', 'Affected work', 2020, '{}', '{}', FALSE, 1),
                ('W2', 'Unaffected sibling', 2021, '{}', '{}', FALSE, 1),
                ('W3', 'Unrelated work', 2022, '{}', '{}', FALSE, 1)
            """
        )
        skg_conn.execute(
            """
            INSERT INTO ac_skg_edges(
                edge_id, src, dst, direction, n_articles, article_refs,
                evidence_strength, confidence
            ) VALUES
                ('e-shared', 'x', 'y', 'positive', 2, '["W1", "W2"]', 'rct', 0.9),
                ('e-unrelated', 'x', 'z', 'positive', 1, '["W3"]', 'observational', 0.5)
            """
        )
        skg_conn.execute(
            """
            INSERT INTO ac_skg_edge_evidence(
                edge_id, claim_id, openalex_id, src, dst, direction,
                evidence_strength, confidence, skg_version
            ) VALUES
                ('e-shared', 'c-1', 'W1', 'x', 'y', 'positive', 'rct', 0.9, 1),
                ('e-shared', 'c-2', 'W2', 'x', 'y', 'positive', 'observational', 0.6, 1),
                ('e-unrelated', 'c-3', 'W3', 'x', 'z', 'positive', 'observational', 0.5, 1)
            """
        )
        skg_conn.execute(
            """
            INSERT INTO ac_skg_simulation_parameters(
                numeric_id, openalex_id, canonical_name, estimate_type,
                point_estimate, evidence_strength, linked_claim_ids_json, linked_edges_json
            ) VALUES
                ('p-w1', 'W1', 'macro.x', 'ate', 100.0, 'rct', '["c-1"]', '["e-shared"]'),
                ('p-w2', 'W2', 'macro.x', 'ate', 10.0, 'observational', '["c-2"]', '["e-shared"]')
            """
        )

    with duckdb.connect(str(skg_path)) as skg_conn:
        retraction_report = apply_claim_adjudication_status_replay_to_skg(
            skg_conn, store, retracted_ref
        )
        with pytest.raises(ValueError, match="claim-adjudication status replay lineage mismatch"):
            apply_claim_adjudication_status_replay_to_skg(skg_conn, store, missing_status_link_ref)
        with pytest.raises(ValueError, match="claim-adjudication status replay profile mismatch"):
            apply_claim_adjudication_status_replay_to_skg(skg_conn, store, wrong_schema_ref)
        with pytest.raises(ValueError, match="publication status replay stale for work: W1"):
            apply_claim_adjudication_status_replay_to_skg(skg_conn, store, active_ref)
        with pytest.raises(
            ValueError,
            match="publication status replay equal-time conflict for work: W1",
        ):
            apply_claim_adjudication_status_replay_to_skg(skg_conn, store, equal_time_conflict_ref)
        after_missing_link = skg_conn.execute(
            "SELECT retracted FROM ac_skg_articles WHERE openalex_id = 'W1'"
        ).fetchone()
        first_edge = skg_conn.execute(
            "SELECT article_refs, n_articles FROM ac_skg_edges WHERE edge_id = 'e-shared'"
        ).fetchone()
        unrelated_edge = skg_conn.execute(
            "SELECT article_refs, n_articles FROM ac_skg_edges WHERE edge_id = 'e-unrelated'"
        ).fetchone()

    assert retraction_report["updated_work_ids"] == ["W1"]
    assert retraction_report["affected_edges"] == ["e-shared"]
    assert retraction_report["removed_edges"] == []
    assert after_missing_link == (True,)
    assert first_edge == ('["W2"]', 1)
    assert unrelated_edge == ('["W3"]', 1)
    graph = ScholarKnowledgeGraph(skg_path, tmp_path / "prior-index-retracted")
    try:
        retracted_prior = graph.get_parameter_prior("macro.x")
    finally:
        graph.close()
    assert retracted_prior is not None
    assert retracted_prior.n_studies == 1
    assert retracted_prior.prior_mean == pytest.approx(10.0)

    with duckdb.connect(str(skg_path)) as skg_conn:
        correction_report = apply_claim_adjudication_status_replay_to_skg(
            skg_conn, store, corrected_ref
        )
        corrected_status = skg_conn.execute(
            "SELECT retracted FROM ac_skg_articles WHERE openalex_id = 'W1'"
        ).fetchone()
        with pytest.raises(ValueError, match="publication status replay stale for work: W1"):
            apply_claim_adjudication_status_replay_to_skg(skg_conn, store, active_ref)
        concern_report = apply_claim_adjudication_status_replay_to_skg(
            skg_conn, store, uncertain_ref
        )
        unknown_edge_quality = skg_conn.execute(
            "SELECT quality_signals_json FROM ac_skg_edges WHERE edge_id = 'e-shared'"
        ).fetchone()

    assert correction_report["unknown_work_ids"] == ["W1"]
    assert corrected_status == (None,)
    assert concern_report["unknown_work_ids"] == ["W1"]
    assert unknown_edge_quality is not None
    assert json.loads(str(unknown_edge_quality[0]))["publication_status_unknown_work_ids"] == ["W1"]
    graph = ScholarKnowledgeGraph(skg_path, tmp_path / "prior-index-unknown")
    try:
        uncertain_prior = graph.get_parameter_prior("macro.x")
    finally:
        graph.close()
    assert uncertain_prior is not None
    assert uncertain_prior.n_studies == 1
    assert uncertain_prior.prior_mean == pytest.approx(10.0)

    with duckdb.connect(str(skg_path)) as skg_conn:
        reinstatement_report = apply_claim_adjudication_status_replay_to_skg(
            skg_conn, store, reinstated_ref
        )
        with pytest.raises(ValueError, match="publication status replay stale for work: W1"):
            apply_claim_adjudication_status_replay_to_skg(skg_conn, store, retracted_ref)
        final_article = skg_conn.execute(
            "SELECT retracted, skg_version FROM ac_skg_articles WHERE openalex_id = 'W1'"
        ).fetchone()
        final_head = skg_conn.execute(
            "SELECT description FROM ac_skg_versions WHERE version_id = ?",
            [final_article[1]],
        ).fetchone()
        historical_head = skg_conn.execute(
            "SELECT description FROM ac_skg_versions WHERE version_id = ?",
            [retraction_report["version_id"]],
        ).fetchone()
        final_edge = skg_conn.execute(
            "SELECT article_refs, n_articles, quality_signals_json "
            "FROM ac_skg_edges WHERE edge_id = 'e-shared'"
        ).fetchone()

    assert reinstatement_report["updated_work_ids"] == ["W1"]
    assert final_article is not None
    assert final_article[0] is False
    assert final_head is not None
    replay_head = json.loads(str(final_head[0]))
    assert replay_head["status_replay_ref"] == str(reinstated_ref.artifact_id)
    assert replay_head["effective_at"] == "2025-04-01T00:00:00+00:00"
    assert historical_head is not None
    historical_replay_head = json.loads(str(historical_head[0]))
    assert historical_replay_head["status_replay_ref"] == str(retracted_ref.artifact_id)
    assert historical_replay_head["effective_at"] == "2025-01-15T00:00:00+00:00"
    assert final_edge is not None
    assert final_edge[:2] == ('["W1", "W2"]', 2)
    assert json.loads(str(final_edge[2]))["publication_status_replay_ref"] == str(
        reinstated_ref.artifact_id
    )
    graph = ScholarKnowledgeGraph(skg_path, tmp_path / "prior-index-reinstated")
    try:
        reinstated_prior = graph.get_parameter_prior("macro.x")
    finally:
        graph.close()
    assert reinstated_prior is not None
    assert reinstated_prior.n_studies == 2
    assert reinstated_prior.prior_mean == pytest.approx((100.0 + 10.0 * 0.3) / 1.3)

    assert read_claim_adjudication_status_replay(store, retracted_ref) == retracted
    assert {
        item.openalex_id
        for item in validate_claim_adjudication_input_batch(store, current_ref).items
    } == {"W1", "W2"}


def test_claim_adjudication_same_time_conflicting_statuses_persist_as_unknown(tmp_path) -> None:
    config = AcademicBatchConfig(snapshot_root=tmp_path / "snap")
    article = _fixture_article()
    config.article_extraction_results_path.parent.mkdir(parents=True, exist_ok=True)
    config.article_extraction_results_path.write_text(
        article.model_dump_json() + "\n", encoding="utf-8"
    )
    store = FileSystemCAS(config.claim_adjudication_cas_root)
    events = [
        {
            "event_id": "status-retraction",
            "event_type": "retraction",
            "effective_at": "2025-06-01T12:00:00Z",
            "source_ref": "sha256:" + "a" * 64,
        },
        {
            "event_id": "status-reinstatement",
            "event_type": "reinstatement",
            "effective_at": "2025-06-01T12:00:00Z",
            "source_ref": "sha256:" + "z" * 64,
        },
    ]

    persisted_refs = []
    for ordered_events in (events, list(reversed(events))):
        _write_jsonl(
            config.merged_records_path,
            [{"id": article.openalex_id, "publication_status_events": ordered_events}],
        )
        input_ref = produce_claim_adjudication_input(config, store=store)
        persisted_refs.append(input_ref)
        batch = validate_claim_adjudication_input_batch(store, input_ref)
        assert batch.items == []

    assert persisted_refs[0].artifact_id != persisted_refs[1].artifact_id
