from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

import polisyos.lex as lex
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.data_forge.domains.legal.contracts import LegalDocSource
from polisyos.data_forge.domains.legal.corpus import (
    build_legal_structure,
    build_version_index,
    ingest_legal_doc_bytes,
)
from polisyos.data_forge.domains.legal.source_relation import (
    LegalSourceRelationVerificationMissingError,
)
from polisyos.data_forge.read_api.legal import export_normative_claim_sets
from polisyos.fabric.claims.persist import load_doc_meta, load_json_artifact
from polisyos.fabric.io.db import SimulationDB
from polisyos.fabric.world import load_world_facts
from polisyos.fabric.world.materialize import materialize_world_duckdb_from_fact_log
from polisyos.ir.loading.citations import CitationRef, DocumentRef
from polisyos.ir.loading.norm_pack import NormPack
from polisyos.ir.world.abi import NodeKind
from polisyos.ir.world.claim import Claim, ClaimSourceKind
from polisyos.ir.world.predicates import WORLD_ARTIFACT_ID, WORLD_KIND
from polisyos.lex.api import assemble_norm_pack
from polisyos.lex.normpack.assemble_pack import (
    _claim_set_matches_request,
    claims_to_norm_rules,
)
from polisyos.lex.normpack.assemble_pack import (
    project_claim_norm_rule as project_claim_norm_rule_owner,
)
from polisyos.lex.normpack.types import NormPackBudgets, NormPackBuildRequest


def _ua_source(*, official_id: str, effective_from: str) -> LegalDocSource:
    return LegalDocSource(
        official_id=official_id,
        canonical_url=None,
        license="public",
        jurisdiction="UA",
        language="uk",
        source_type="legal_manual_seed",
        source_url="https://zakon.example/act",
        published_at_iso=effective_from,
        effective_from_iso=effective_from,
        effective_to_iso=None,
        effective_to_status="open",
        retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _doc_citation(*, fragment_id: str) -> CitationRef:
    return CitationRef(
        doc=DocumentRef(doc_id="doc.demo", doc_version_id="docv.demo"),
        fragment_id=fragment_id,
    )


def _claim(
    *,
    claim_id: str,
    predicate_id: str,
    value_text: str,
    unit_id: str | None,
    fragment_id: str,
) -> Claim:
    return Claim(
        claim_id=claim_id,
        predicate_id=predicate_id,
        subject_id="lex.norm",
        subject_text=None,
        value_text=value_text,
        value_decimal=Decimal(value_text) if value_text.replace(".", "", 1).isdigit() else None,
        unit_id=unit_id,
        confidence=Decimal("0.6"),
        source_kind=ClaimSourceKind.DOC,
        citations=[_doc_citation(fragment_id=fragment_id)],
        jurisdiction="ua",
        domain="roads",
        qualifiers={"op": "<="},
        props={"lex": {"extractor_id": "lex.norm_extractor.regex_v1"}},
    )


def _load_norm_pack(cas: FileSystemCAS, artifact_id: str) -> NormPack:
    payload = json.loads(cas.get_bytes(ArtifactID.model_validate(artifact_id)))
    return NormPack.model_validate(payload)


def test_claim_set_replay_refuses_unknown_end_but_recomputes_open_and_bounded_dates() -> None:
    unknown_end = SimpleNamespace(
        jurisdiction="UA",
        props={"lex": {"effective_from": "2025-01-01"}},
    )
    open_end = SimpleNamespace(
        jurisdiction="UA",
        props={"lex": {"effective_from": "2025-01-01", "effective_to_is_open": True}},
    )
    bounded_end = SimpleNamespace(
        jurisdiction="UA",
        props={
            "lex": {
                "effective_from": "2025-01-01",
                "effective_to": "2025-12-31",
                "effective_to_is_open": False,
            }
        },
    )

    def matches(meta: object, as_of: str) -> bool:
        return _claim_set_matches_request(
            claim_set_payload={},
            meta=meta,
            jurisdiction_norm="ua",
            domain_norm=None,
            as_of_norm=as_of,
        )

    assert not matches(unknown_end, "2025-06-01")
    assert matches(open_end, "2025-06-01")
    assert matches(bounded_end, "2025-06-01")
    assert not matches(bounded_end, "2026-01-01")


def _seed_bridge_db(db_path: Path) -> None:
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            CREATE TABLE lex_normative_facts (
                fact_id VARCHAR,
                doc_id VARCHAR,
                doc_name VARCHAR,
                doc_reestr_code VARCHAR,
                doc_type VARCHAR,
                doc_status VARCHAR,
                jurisdiction VARCHAR,
                top_domain VARCHAR,
                effective_from VARCHAR,
                effective_to VARCHAR,
                provision_anchor VARCHAR,
                provision_citation VARCHAR,
                subject_en VARCHAR,
                subject_uk VARCHAR,
                object_en VARCHAR,
                object_uk VARCHAR,
                predicate VARCHAR,
                action_canon VARCHAR,
                norm_type_canon VARCHAR,
                constraint_type_canon VARCHAR,
                fact_text VARCHAR,
                confidence DOUBLE,
                thresholds_json VARCHAR,
                source_quote_uk VARCHAR,
                source_quote_start INTEGER,
                source_quote_end INTEGER
            )
            """
        )
        con.execute(
            """
            CREATE TABLE lex_provisions (
                doc_id VARCHAR,
                anchor_path VARCHAR,
                kind VARCHAR,
                struct_kind VARCHAR,
                section_role VARCHAR,
                provision_text VARCHAR
            )
            """
        )
        con.executemany(
            """
            INSERT INTO lex_normative_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "fact.speed_50",
                    "law-a",
                    "Road Law A",
                    "0001",
                    "Закон",
                    "active",
                    "UA",
                    "roads",
                    "2025-01-01",
                    None,
                    "article:1",
                    "стаття 1",
                    "road_user",
                    "користувач дороги",
                    "50 km",
                    "50 км",
                    "requires",
                    "speed_limit",
                    "obligation",
                    "speed_limit",
                    "Максимальна швидкість не повинна перевищувати 50 км.",
                    0.91,
                    '[{"metric":"max_speed_kmh","operator":"<=","value_decimal":"50","unit":"km"}]',
                    "Максимальна швидкість не повинна перевищувати 50 км.",
                    0,
                    51,
                ),
                (
                    "fact.speed_60",
                    "law-b",
                    "Road Law B",
                    "0002",
                    "Закон",
                    "active",
                    "UA",
                    "roads",
                    "2025-01-01",
                    None,
                    "article:1",
                    "стаття 1",
                    "road_user",
                    "користувач дороги",
                    "60 km",
                    "60 км",
                    "requires",
                    "speed_limit",
                    "obligation",
                    "speed_limit",
                    "Максимальна швидкість не повинна перевищувати 60 км.",
                    0.89,
                    '[{"metric":"max_speed_kmh","operator":"<=","value_decimal":"60","unit":"km"}]',
                    "Максимальна швидкість не повинна перевищувати 60 км.",
                    0,
                    51,
                ),
            ],
        )
        con.executemany(
            "INSERT INTO lex_provisions VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    "law-a",
                    "article:1",
                    "article",
                    "article",
                    "normative_unit",
                    "Максимальна швидкість не повинна перевищувати 50 км.",
                ),
                (
                    "law-b",
                    "article:1",
                    "article",
                    "article",
                    "normative_unit",
                    "Максимальна швидкість не повинна перевищувати 60 км.",
                ),
            ],
        )


def test_claim_to_norm_rule_mapping_is_deterministic() -> None:
    claim = Claim(
        claim_id="claim.sample",
        predicate_id="roads.max_speed_kmh",
        subject_id="lex.norm",
        subject_text=None,
        value_text="50",
        value_decimal=Decimal("50"),
        unit_id="km",
        confidence=Decimal("0.6"),
        source_kind=ClaimSourceKind.DOC,
        citations=[
            _doc_citation(fragment_id="frag.b"),
            _doc_citation(fragment_id="frag.a"),
        ],
        jurisdiction="ua",
        domain="roads",
        qualifiers={"op": "<="},
        props={"lex": {"extractor_id": "lex.norm_extractor.regex_v1"}},
    )

    kwargs = {
        "claims_by_id": {claim.claim_id: claim},
        "canonical_claim_ids": [claim.claim_id],
        "jurisdiction_norm": "ua",
        "conflict_set_by_winner": {},
        "trust_by_target": {},
        "extractor_id_by_claim": {claim.claim_id: "lex.norm_extractor.regex_v1"},
    }

    first = claims_to_norm_rules(**kwargs)
    second = claims_to_norm_rules(**kwargs)

    assert first[0].model_dump(mode="python") == second[0].model_dump(mode="python")
    assert first[0].norm_id == claim.claim_id
    assert [ref.provision_id for ref in first[0].provision_refs] == ["frag.a", "frag.b"]
    assert first[0].backend_metadata["operator"] == "<="

    runtime_like = {"started_at", "ended_at", "event_id", "run_id", "trace_id"}
    assert not runtime_like.intersection(first[0].backend_metadata)


def test_public_claim_rule_projection_matches_legacy_singleton_mapping() -> None:
    claim = _claim(
        claim_id="claim.source",
        predicate_id="roads.max_speed_kmh",
        value_text="50",
        unit_id="km",
        fragment_id="frag.source",
    )
    (legacy_rule,) = claims_to_norm_rules(
        claims_by_id={claim.claim_id: claim},
        canonical_claim_ids=[claim.claim_id],
        jurisdiction_norm="ua",
        conflict_set_by_winner={},
        trust_by_target={},
        extractor_id_by_claim={},
    )

    assert "project_claim_norm_rule" in lex.__all__
    assert lex.project_claim_norm_rule is project_claim_norm_rule_owner
    assert lex.project_claim_norm_rule(claim=claim, jurisdiction_norm="ua") == legacy_rule


def test_norm_rule_sorting_is_deterministic() -> None:
    claims = [
        _claim(
            claim_id="claim.speed_60",
            predicate_id="roads.max_speed_kmh",
            value_text="60",
            unit_id="km",
            fragment_id="frag.speed_60",
        ),
        _claim(
            claim_id="claim.lane_35",
            predicate_id="roads.lane_width_min_m",
            value_text="3.5",
            unit_id="m",
            fragment_id="frag.lane_35",
        ),
        _claim(
            claim_id="claim.speed_50",
            predicate_id="roads.max_speed_kmh",
            value_text="50",
            unit_id="km",
            fragment_id="frag.speed_50",
        ),
    ]
    by_id = {claim.claim_id: claim for claim in claims}

    rules_1 = claims_to_norm_rules(
        claims_by_id=by_id,
        canonical_claim_ids=["claim.speed_60", "claim.lane_35", "claim.speed_50"],
        jurisdiction_norm="ua",
        conflict_set_by_winner={},
        trust_by_target={},
        extractor_id_by_claim={claim.claim_id: "lex.norm_extractor.regex_v1" for claim in claims},
    )
    rules_2 = claims_to_norm_rules(
        claims_by_id=by_id,
        canonical_claim_ids=["claim.speed_50", "claim.speed_60", "claim.lane_35"],
        jurisdiction_norm="ua",
        conflict_set_by_winner={},
        trust_by_target={},
        extractor_id_by_claim={claim.claim_id: "lex.norm_extractor.regex_v1" for claim in claims},
    )

    assert [rule.norm_id for rule in rules_1] == [rule.norm_id for rule in rules_2]


def test_normpack_phase17_end_to_end(tmp_path: Path) -> None:
    """Persist and consume a candidate pack from explicitly manual seed bytes.

    These test-authored inputs exercise candidate computation only; they do not
    establish legal source-relation verification or protected legal authority.
    """
    cas = FileSystemCAS(tmp_path / "cas")
    db = SimulationDB(db_path=str(tmp_path / "sim.duckdb"))

    doc_a_text = """
ЗАКОН УКРАЇНИ

Стаття 1. Дорожній рух
norm: roads.max_speed_kmh <= 50 [km]
norm: roads.lane_width_min_m >= 3.5 [m]
""".strip()

    doc_b_text = """
ЗАКОН УКРАЇНИ

Стаття 1. Дорожній рух
norm: roads.max_speed_kmh <= 60 [km]
""".strip()

    ingest_a = ingest_legal_doc_bytes(
        cas=cas,
        fact_log_root=tmp_path,
        source=_ua_source(official_id="UA:LAW-A", effective_from="2025-01-01"),
        raw_bytes=doc_a_text.encode("utf-8"),
        mime="text/plain",
    )
    ingest_b = ingest_legal_doc_bytes(
        cas=cas,
        fact_log_root=tmp_path,
        source=_ua_source(official_id="UA:LAW-B", effective_from="2025-01-01"),
        raw_bytes=doc_b_text.encode("utf-8"),
        mime="text/plain",
    )

    build_legal_structure(
        cas=cas,
        fact_log_root=tmp_path,
        doc_meta_artifact_id=ingest_a.doc_meta_artifact_id,
    )
    build_legal_structure(
        cas=cas,
        fact_log_root=tmp_path,
        doc_meta_artifact_id=ingest_b.doc_meta_artifact_id,
    )

    build_version_index(
        cas=cas,
        fact_log_root=tmp_path,
        doc_source_id=ingest_a.doc_source_id,
    )
    build_version_index(
        cas=cas,
        fact_log_root=tmp_path,
        doc_source_id=ingest_b.doc_source_id,
    )

    request = NormPackBuildRequest(
        jurisdiction="ua",
        as_of="2025-06-01",
        domain="roads",
    )

    result_1 = assemble_norm_pack(
        cas=cas,
        fact_log_root=tmp_path,
        request=request,
        db=None,
    )
    result_2 = assemble_norm_pack(
        cas=cas,
        fact_log_root=tmp_path,
        request=request,
        db=None,
    )

    assert result_1.claim_set_artifact_ids
    fact_rows = load_world_facts(
        tmp_path,
        columns=["subject_id", "predicate_id", "object_value"],
    ).to_dict("records")
    node_kinds: dict[str, str] = {}
    node_artifacts: dict[str, str] = {}
    for row in fact_rows:
        if row["predicate_id"] == WORLD_KIND:
            node_kinds[str(row["subject_id"])] = str(row["object_value"])
        elif row["predicate_id"] == WORLD_ARTIFACT_ID:
            node_artifacts[str(row["subject_id"])] = str(row["object_value"])
    event_payloads = [
        load_json_artifact(cas, artifact_id)
        for node_id, artifact_id in node_artifacts.items()
        if node_kinds.get(node_id) == NodeKind.WORLD_EVENT.value
    ]
    extraction_events = [
        event
        for event in event_payloads
        if event["activity"]["activity_id"] == "prov.activity.lex_norms.extract"
    ]
    assert extraction_events
    assert all(
        event["props"]["pipeline"] == "lex.normpack.extract_norm_claims_v2"
        for event in extraction_events
    )
    raw_claim_set_artifact_ids = [
        ref["artifact_id"]
        for event in extraction_events
        for ref in event["outputs"]
        if isinstance(ref.get("artifact_id"), str)
    ]
    assert raw_claim_set_artifact_ids
    raw_claim_set_payloads = [
        load_json_artifact(cas, artifact_id) for artifact_id in raw_claim_set_artifact_ids
    ]
    assert all(payload["stage"] == "lex_norm_extract_v2" for payload in raw_claim_set_payloads)
    assert all(
        load_doc_meta(cas, row.doc_meta_artifact_id).props.get("source_type") == "legal_manual_seed"
        for row in result_1.selected_doc_versions
    )
    assert {row.effective_to_status for row in result_1.selected_doc_versions} == {"open"}
    assert {row.effective_from for row in result_1.selected_doc_versions} == {"2025-01-01"}
    assert result_1.norm_pack_artifact_id == result_2.norm_pack_artifact_id
    assert cas.has(ArtifactID.model_validate(result_1.norm_pack_artifact_id))

    norm_pack = _load_norm_pack(cas, result_1.norm_pack_artifact_id)
    assert norm_pack.norms
    assert result_1.selection_coverage.status == "not_established"
    assert norm_pack.metadata["selection_coverage_status"] == "not_established"
    selected_rows = norm_pack.metadata["selected_doc_versions"]
    assert len(selected_rows) == len(result_1.selected_doc_versions)
    assert {row["doc_meta_artifact_id"] for row in selected_rows} == {
        row.doc_meta_artifact_id for row in result_1.selected_doc_versions
    }
    assert all(
        row["effective_to_status"] in {"open", "bounded", "unknown"} for row in selected_rows
    )
    pack_manifest = cas.get_manifest(ArtifactID.model_validate(result_1.norm_pack_artifact_id))
    assert {
        str(input_ref.artifact_id)
        for input_ref in pack_manifest.inputs
        if input_ref.role == "selected_doc_meta"
    } == {row.doc_meta_artifact_id for row in result_1.selected_doc_versions}
    assert norm_pack.metadata["selection_coverage"]["full_applicable_legal_corpus"] == (
        "not_established"
    )
    assemble_event = load_json_artifact(cas, result_1.world_event_artifact_id)
    assert assemble_event["props"]["selected_doc_versions"] == selected_rows

    limited_request = NormPackBuildRequest(
        jurisdiction="ua",
        as_of="2025-06-01",
        domain="roads",
        budgets=NormPackBudgets(max_provisions=1),
    )
    limited_result = assemble_norm_pack(
        cas=cas,
        fact_log_root=tmp_path,
        request=limited_request,
        db=None,
        segment_name="normpack_limited_provision_coverage",
    )
    assert limited_result.selection_coverage.status == "limited"
    assert (limited_result.selection_coverage.provisions.candidate_count or 0) > 1
    assert len(limited_result.selection_coverage.provisions.selected_ids) == 1
    assert len(limited_result.selection_coverage.provisions.omitted_ids or ()) == (
        (limited_result.selection_coverage.provisions.candidate_count or 0) - 1
    )
    limited_pack = _load_norm_pack(cas, limited_result.norm_pack_artifact_id)
    assert limited_pack.metadata["selection_coverage_status"] == "limited"
    assert len(limited_pack.metadata["selection_coverage"]["provisions"]["omitted_ids"]) == (
        limited_result.selection_coverage.provisions.candidate_count - 1
    )
    limited_event = load_json_artifact(cas, limited_result.world_event_artifact_id)
    assert limited_event["props"]["selection_coverage"]["provisions"]["status"] == "limited"
    assert cas.has(ArtifactID.model_validate(limited_result.world_event_artifact_id))

    limited_doc_result = assemble_norm_pack(
        cas=cas,
        fact_log_root=tmp_path,
        request=NormPackBuildRequest(
            jurisdiction="ua",
            as_of="2025-06-01",
            domain="roads",
            budgets=NormPackBudgets(max_docs=1),
        ),
        db=None,
        segment_name="normpack_limited_document_coverage",
    )
    document_coverage = limited_doc_result.selection_coverage.documents
    assert document_coverage.status == "limited"
    assert document_coverage.candidate_count == 2
    assert len(document_coverage.selected_ids) == 1
    assert len(document_coverage.omitted_ids or ()) == 1
    assert "max_docs_truncated" in document_coverage.reason_codes
    limited_doc_pack = _load_norm_pack(cas, limited_doc_result.norm_pack_artifact_id)
    assert limited_doc_pack.metadata["selection_coverage_status"] == "limited"
    limited_doc_event = load_json_artifact(cas, limited_doc_result.world_event_artifact_id)
    assert limited_doc_event["props"]["selection_coverage"]["documents"]["status"] == "limited"

    limited_claim_result = assemble_norm_pack(
        cas=cas,
        fact_log_root=tmp_path,
        request=NormPackBuildRequest(
            jurisdiction="ua",
            as_of="2025-06-01",
            domain="roads",
            budgets=NormPackBudgets(max_claims=1),
        ),
        db=None,
        segment_name="normpack_limited_claim_coverage",
    )
    claim_coverage = limited_claim_result.selection_coverage.claims
    assert claim_coverage.status == "limited"
    assert claim_coverage.candidate_ids is not None
    assert claim_coverage.candidate_count == len(claim_coverage.candidate_ids) > 1
    assert len(claim_coverage.selected_ids) == 1
    assert len(claim_coverage.omitted_ids or ()) == claim_coverage.candidate_count - 1
    assert set(claim_coverage.selected_ids).isdisjoint(claim_coverage.omitted_ids or ())
    assert set(claim_coverage.selected_ids).union(claim_coverage.omitted_ids or ()) == set(
        claim_coverage.candidate_ids
    )
    assert "max_claims_truncated" in claim_coverage.reason_codes
    limited_claim_pack = _load_norm_pack(cas, limited_claim_result.norm_pack_artifact_id)
    assert limited_claim_pack.metadata["selection_coverage"]["claims"]["omitted_ids"] == list(
        claim_coverage.omitted_ids or ()
    )

    claim_set_payloads = [
        load_json_artifact(cas, artifact_id) for artifact_id in result_1.claim_set_artifact_ids
    ]
    assert all(payload["claims"] for payload in claim_set_payloads)
    candidate_request = NormPackBuildRequest(
        jurisdiction="ua",
        as_of="2025-06-01",
        domain="roads",
        claim_set_artifact_ids=result_1.claim_set_artifact_ids,
    )
    candidate_result = assemble_norm_pack(
        cas=cas,
        fact_log_root=tmp_path,
        request=candidate_request,
        db=None,
        segment_name="normpack_manual_candidate_claim_set_replay",
    )
    assert candidate_result.claim_set_artifact_ids == result_1.claim_set_artifact_ids
    assert len(candidate_result.selected_doc_versions) == 2
    assert candidate_result.selected_fragment_ids
    assert all(
        "selected_via=claim_set_artifact_ids" in row.explanation
        for row in candidate_result.selected_doc_versions
    )
    candidate_pack = _load_norm_pack(cas, candidate_result.norm_pack_artifact_id)
    assert candidate_pack.norms
    assert set(candidate_pack.metadata["source_doc_version_ids"]) == {
        row.doc_version_id for row in candidate_result.selected_doc_versions
    }

    materialize_world_duckdb_from_fact_log(tmp_path, db, cas)

    event_count = db.conn.execute(
        "SELECT COUNT(*) FROM world.world_events WHERE event_kind = 'assemble_norm_pack'"
    ).fetchone()[0]
    assert event_count >= 1
    candidate_event_count = db.conn.execute(
        "SELECT COUNT(*) FROM world.world_events WHERE event_id = ? "
        "AND event_kind = 'assemble_norm_pack'",
        [candidate_result.world_event_id],
    ).fetchone()[0]
    assert candidate_event_count == 1

    for rule in norm_pack.norms:
        for provision_ref in rule.provision_refs:
            row = db.conn.execute(
                "SELECT COUNT(*) FROM world.doc_fragments WHERE fragment_id = ?",
                [provision_ref.provision_id],
            ).fetchone()
            assert row is not None
            assert row[0] == 1

    assert result_1.conflict_set_ids
    placeholders = ", ".join(["?"] * len(result_1.conflict_set_ids))
    winners_before = dict(
        db.conn.execute(
            f"""
            SELECT conflict_set_id, winner_claim_id
            FROM world.conflict_sets
            WHERE conflict_set_id IN ({placeholders})
            """,
            result_1.conflict_set_ids,
        ).fetchall()
    )

    materialize_world_duckdb_from_fact_log(tmp_path, db, cas)
    winners_after = dict(
        db.conn.execute(
            f"""
            SELECT conflict_set_id, winner_claim_id
            FROM world.conflict_sets
            WHERE conflict_set_id IN ({placeholders})
            """,
            result_1.conflict_set_ids,
        ).fetchall()
    )
    assert winners_before == winners_after


def test_normpack_export_refuses_unverified_source_relation_before_outputs(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "lex.duckdb"
    _seed_bridge_db(db_path)

    with duckdb.connect(str(db_path), read_only=True) as con:
        assert con.execute("SELECT COUNT(*) FROM lex_normative_facts").fetchone()[0] == 2

    cas_root = tmp_path / "cas"
    fact_log_root = tmp_path / "fact_log"
    output_dir = tmp_path / "claim_exports"
    assert not cas_root.exists()
    assert not fact_log_root.exists()
    assert not output_dir.exists()

    before_entries = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}
    before_files = {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }

    with pytest.raises(LegalSourceRelationVerificationMissingError) as refusal:
        export_normative_claim_sets(
            db_path=db_path,
            cas_root=cas_root,
            fact_log_root=fact_log_root,
            output_dir=output_dir,
        )

    assert refusal.value.refusal.code == "legal_source_relation_verification_not_established"
    assert refusal.value.refusal.status == "verification_missing"
    assert not cas_root.exists()
    assert not fact_log_root.exists()
    assert not output_dir.exists()
    assert {path.relative_to(tmp_path) for path in tmp_path.rglob("*")} == before_entries
    assert {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    } == before_files
