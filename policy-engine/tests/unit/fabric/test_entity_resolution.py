from __future__ import annotations

import hashlib
import json
import unicodedata
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.fabric.entity_resolution import (
    EntityMatchBatch,
    EntityMatchCandidate,
    EntityMatchStore,
    EntityNameVariant,
    EntityRecord,
    WeightedEntityMatchResolver,
)
from polisyos.fabric.world.materialize import (
    WorldGraphEdgeRecord,
    WorldGraphNodeRecord,
    WorldGraphSnapshot,
    build_world_kuzu_conflict_query,
    build_world_kuzu_origin_query,
    build_world_kuzu_policy_impact_query,
    query_world_conflict_neighborhood,
    query_world_entity_neighborhood,
    query_world_kuzu_conflict_neighborhood,
    query_world_kuzu_entity_neighborhood,
    query_world_kuzu_origin_trace,
    query_world_kuzu_policy_impact,
    query_world_kuzu_source_overlap,
    query_world_origin_trace,
    query_world_policy_impact,
    query_world_source_overlap,
)


def test_probabilistic_entity_resolution_is_explainable_and_reversible(tmp_path: Path) -> None:
    resolver = WeightedEntityMatchResolver()
    records = [
        EntityRecord(
            entity_id="wb:usa",
            canonical_name="United States",
            source="worldbank",
            aliases=["USA", "United States of America"],
            identifiers={"iso3": "USA"},
            attributes={"region": "north_america"},
        ),
        EntityRecord(
            entity_id="who:us",
            canonical_name="United States of America",
            source="who",
            aliases=["United States", "USA"],
            identifiers={"iso3": "USA"},
            attributes={"region": "north_america"},
        ),
        EntityRecord(
            entity_id="unesco:fr",
            canonical_name="France",
            source="unesco",
            aliases=["French Republic"],
            identifiers={"iso3": "FRA"},
            attributes={"region": "europe"},
        ),
    ]

    matches = resolver.resolve(records, min_confidence=0.6)

    assert len(matches) == 1
    candidate = matches[0]
    assert (candidate.left_source, candidate.right_source) == tuple(
        record.source for record in sorted(records[:2], key=lambda record: record.scope_id)
    )
    assert candidate.confidence >= 0.6
    assert any(item.evidence_type == "identifier_overlap" for item in candidate.evidence)

    store = EntityMatchStore(FileSystemCAS(tmp_path / "cas"))
    batch_ref = store.persist_candidates(
        matches, method=resolver.method, metadata={"fixture": "true"}
    )
    assert batch_ref.manifest_profile_sha256 is not None
    loaded = store.load_candidates(batch_ref)
    assert loaded.candidates[0].match_id == candidate.match_id

    override_ref = store.persist_override(
        candidate,
        status="accepted",
        actor="fabric.test.reviewer",
        reason="iso3 identifier and region agree across sources",
        provenance_ref="sha256:" + ("a" * 64),
        merge_governance_ref="merge-review:entity:usa:1",
    )
    assert override_ref.manifest_profile_sha256 is not None
    override = store.load_override(override_ref)
    audit = store.list_override_audit()
    override_payload = store.load_candidates(batch_ref)
    assert override_ref.kind == "fabric.entity_resolution.override"
    assert override.candidate.override_status == "accepted"
    assert override.candidate.merge_governance_ref == "merge-review:entity:usa:1"
    assert override.audit.actor == "fabric.test.reviewer"
    assert audit[0][1].match_id == candidate.match_id
    assert override_payload.candidates[0].override_status == "candidate"

    history_path = tmp_path / "cas" / "entity_resolution" / "entity_resolution_overrides.jsonl"
    history_before = history_path.read_bytes()
    history_row = json.loads(history_before)
    assert history_row["kind"] == override_ref.kind
    assert history_row["media_type"] == override_ref.media_type
    assert history_row["manifest_profile_sha256"] == override_ref.manifest_profile_sha256
    assert store.list_override_audit() == audit
    assert history_path.read_bytes() == history_before


def test_entity_store_rejects_same_bytes_foreign_kind_and_schema_views(tmp_path: Path) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    store = EntityMatchStore(cas)
    candidate = WeightedEntityMatchResolver().resolve(
        [
            EntityRecord(
                entity_id="wb:usa",
                canonical_name="United States",
                source="worldbank",
                identifiers={"iso3": "USA"},
            ),
            EntityRecord(
                entity_id="who:us",
                canonical_name="United States of America",
                source="who",
                identifiers={"iso3": "USA"},
            ),
        ],
        min_confidence=0.5,
    )[0]

    batch_ref = store.persist_candidates([candidate], method=candidate.method)
    batch_payload = json.loads(cas.get_bytes(batch_ref).decode("utf-8"))
    foreign_kind_ref = cas.put_json(
        batch_payload,
        opts=PutOptions(
            kind="fabric.foreign_entity_batch",
            media_type="application/json",
            schema=SchemaInfo(name="fabric.foreign_entity_batch", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    assert foreign_kind_ref.artifact_id == batch_ref.artifact_id
    assert foreign_kind_ref.manifest_profile_sha256 != batch_ref.manifest_profile_sha256
    with pytest.raises(ValueError, match="incompatible"):
        store.load_candidates(foreign_kind_ref)

    override_ref = store.persist_override(
        candidate,
        status="rejected",
        actor="fabric.test.reviewer",
        reason="same-byte schema-view test",
    )
    override_payload = json.loads(cas.get_bytes(override_ref).decode("utf-8"))
    wrong_schema_ref = cas.put_json(
        override_payload,
        opts=PutOptions(
            kind=override_ref.kind,
            media_type=override_ref.media_type,
            schema=SchemaInfo(name="polisyos.fabric.EntityMatchOverride", version="2.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    assert wrong_schema_ref.artifact_id == override_ref.artifact_id
    assert wrong_schema_ref.manifest_profile_sha256 != override_ref.manifest_profile_sha256
    with pytest.raises(ValueError, match="incompatible"):
        store.load_override(wrong_schema_ref)

    history_path = tmp_path / "cas" / "entity_resolution" / "entity_resolution_overrides.jsonl"
    history_before = history_path.read_bytes()
    assert store.list_override_audit()[0][1].match_id == candidate.match_id
    assert history_path.read_bytes() == history_before


def test_entity_override_cannot_accept_without_merge_governance(tmp_path: Path) -> None:
    candidate = WeightedEntityMatchResolver().resolve(
        [
            EntityRecord(
                entity_id="wb:usa",
                canonical_name="United States",
                source="worldbank",
                identifiers={"iso3": "USA"},
            ),
            EntityRecord(
                entity_id="who:us",
                canonical_name="United States of America",
                source="who",
                identifiers={"iso3": "USA"},
            ),
        ],
        min_confidence=0.5,
    )[0]
    store = EntityMatchStore(FileSystemCAS(tmp_path / "cas"))

    with pytest.raises(ValueError, match="merge_governance_ref"):
        store.persist_override(
            candidate,
            status="accepted",
            actor="fabric.test.reviewer",
            reason="missing merge evidence",
            provenance_ref="sha256:" + ("b" * 64),
        )


def test_multilingual_names_are_explainable_candidate_evidence_and_round_trip(
    tmp_path: Path,
) -> None:
    resolver = WeightedEntityMatchResolver()
    left = EntityRecord(
        entity_id="registry:moscow",
        canonical_name="Москва",
        source="registry_ru",
        identifiers={"geonames": "524901"},
        name_locale="ru-Cyrl",
        name_variants=[
            EntityNameVariant(
                raw_name="Moskva",
                language="ru-Latn",
                provenance_ref="source-name:ru-latin",
            )
        ],
        territory="RU",
    )
    right = EntityRecord(
        entity_id="catalog:moscow",
        canonical_name="Moskva",
        source="catalog",
        identifiers={"geonames": "524901"},
        name_locale="ru-Latn",
        territory="RU",
    )

    candidates = resolver.resolve([left, right])
    reversed_candidates = resolver.resolve([right, left])

    assert len(candidates) == len(reversed_candidates) == 1
    candidate = candidates[0]
    assert candidate.match_id == reversed_candidates[0].match_id
    assert candidate.left_record == reversed_candidates[0].left_record
    assert candidate.right_record == reversed_candidates[0].right_record
    assert candidate.left_name_normalizations == reversed_candidates[0].left_name_normalizations
    assert candidate.right_name_normalizations == reversed_candidates[0].right_name_normalizations
    assert candidate.resolution_status == "candidate"
    assert candidate.override_status == "candidate"
    assert candidate.left_record is not None
    assert candidate.left_record.name_variants[0].raw_name == "Moskva"
    cyrillic = [
        item
        for item in candidate.left_name_normalizations
        if item.raw_name == "Москва" and item.normalizer_version == "cyrillic_latn_v1"
    ]
    assert len(cyrillic) == 1
    assert cyrillic[0].normalized_value == "moskva"
    assert cyrillic[0].language == "ru-Cyrl"
    assert cyrillic[0].source == "registry_ru"
    assert any(item.evidence_type == "name_normalization" for item in candidate.evidence)

    cas = FileSystemCAS(tmp_path / "cas")
    store = EntityMatchStore(cas)
    batch_ref = store.persist_candidates(candidates, method=resolver.method)
    loaded = store.load_candidates(batch_ref)
    assert cas.get_manifest(batch_ref.artifact_id).artifact_schema.version == "1.2"
    assert loaded.candidates[0].left_name_normalizations == candidate.left_name_normalizations


def test_unexpanded_candidates_are_byte_stable_when_input_order_changes() -> None:
    records = [
        EntityRecord(
            entity_id="registry:program-1",
            canonical_name="Community Housing Support",
            source="registry",
            identifiers={"program_id": "stable-1"},
            territory="UA",
        ),
        EntityRecord(
            entity_id="catalog:program-9",
            canonical_name="Community Housing Support",
            source="catalog",
            identifiers={"program_id": "stable-1"},
            territory="UA",
        ),
    ]
    resolver = WeightedEntityMatchResolver()

    forward = resolver.resolve(records)
    reversed_input = resolver.resolve(list(reversed(records)))

    assert len(forward) == len(reversed_input) == 1
    forward_payload = forward[0].model_dump(mode="json")
    reversed_payload = reversed_input[0].model_dump(mode="json")
    forward_payload.pop("created_at")
    reversed_payload.pop("created_at")
    assert forward_payload == reversed_payload


def test_legacy_unexpanded_candidate_keeps_legacy_serialized_shape(tmp_path: Path) -> None:
    legacy_record = EntityRecord(
        entity_id="legacy:1",
        canonical_name="Local grant",
        source="legacy",
    )
    legacy_record_bytes = json.dumps(
        legacy_record.model_dump(mode="json"),
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    assert legacy_record_bytes == (
        b'{"entity_id":"legacy:1","canonical_name":"Local grant","source":"legacy",'
        b'"aliases":[],"identifiers":{},"attributes":{},"provenance_ref":null,'
        b'"namespace":null,"name_locale":null,"territory":null,"valid_from":null,"valid_until":null}'
    )

    resolver = WeightedEntityMatchResolver()
    candidate = resolver.resolve(
        [
            EntityRecord(
                entity_id="wb:usa",
                canonical_name="United States",
                source="worldbank",
                identifiers={"iso3": "USA"},
            ),
            EntityRecord(
                entity_id="who:usa",
                canonical_name="United States",
                source="who",
                identifiers={"iso3": "USA"},
            ),
        ]
    )[0]

    payload = candidate.model_dump(mode="json")
    left_record = payload["left_record"]
    assert "resolution_status" not in payload
    assert "left_name_normalizations" not in payload
    assert "right_name_normalizations" not in payload
    assert "name_variants" not in left_record

    cas = FileSystemCAS(tmp_path / "cas")
    store = EntityMatchStore(cas)
    batch_ref = store.persist_candidates([candidate], method=resolver.method)
    assert cas.get_manifest(batch_ref.artifact_id).artifact_schema.version == "1.1"
    assert store.load_candidates(batch_ref).candidates[0].model_dump(mode="json") == payload


def test_similar_names_with_incompatible_ids_are_saved_as_conflicts() -> None:
    candidates = WeightedEntityMatchResolver().resolve(
        [
            EntityRecord(
                entity_id="a:workforce",
                canonical_name="Northshore Workforce Program",
                source="registry_a",
                identifiers={"registry_id": "workforce-1"},
                territory="CA",
            ),
            EntityRecord(
                entity_id="b:workforce",
                canonical_name="Northshore Workforce Programme",
                source="registry_b",
                identifiers={"registry_id": "workforce-2"},
                territory="CA",
            ),
        ],
        min_confidence=0.99,
    )

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.resolution_status == "conflict"
    assert candidate.confidence == 0
    assert candidate.override_status == "candidate"
    conflict = next(
        item for item in candidate.evidence if item.evidence_type == "identity_scope_conflict"
    )
    assert "identifier:registry_id" in conflict.detail


def test_same_name_in_incompatible_territories_is_not_a_match() -> None:
    candidates = WeightedEntityMatchResolver().resolve(
        [
            EntityRecord(
                entity_id="source_a:georgia",
                canonical_name="Georgia",
                source="source_a",
                identifiers={"registry_id": "georgia"},
                territory="US",
            ),
            EntityRecord(
                entity_id="source_b:georgia",
                canonical_name="Georgia",
                source="source_b",
                identifiers={"registry_id": "georgia"},
                territory="GE",
            ),
        ]
    )

    assert len(candidates) == 1
    assert candidates[0].resolution_status == "conflict"
    assert candidates[0].confidence == 0
    assert candidates[0].override_status == "candidate"


def _build_graph_snapshot() -> WorldGraphSnapshot:
    nodes = [
        WorldGraphNodeRecord(node_id="source.worldbank", kind="doc_source", label="World Bank"),
        WorldGraphNodeRecord(node_id="source.unesco", kind="doc_source", label="UNESCO"),
        WorldGraphNodeRecord(node_id="entity.usa", kind="entity.country", label="United States"),
        WorldGraphNodeRecord(node_id="metric.gdp", kind="metric", label="GDP"),
        WorldGraphNodeRecord(node_id="policy.tax", kind="policy_domain", label="Tax Policy"),
        WorldGraphNodeRecord(node_id="conflict.gdp", kind="conflict.record", label="GDP conflict"),
    ]
    edges = [
        WorldGraphEdgeRecord(
            source_id="source.worldbank", target_id="entity.usa", kind="source.describes"
        ),
        WorldGraphEdgeRecord(
            source_id="source.unesco", target_id="entity.usa", kind="source.describes"
        ),
        WorldGraphEdgeRecord(
            source_id="entity.usa", target_id="metric.gdp", kind="metric.references"
        ),
        WorldGraphEdgeRecord(source_id="entity.usa", target_id="policy.tax", kind="policy.impacts"),
        WorldGraphEdgeRecord(
            source_id="entity.usa", target_id="conflict.gdp", kind="conflict.flagged"
        ),
        WorldGraphEdgeRecord(
            source_id="conflict.gdp", target_id="metric.gdp", kind="conflict.about"
        ),
    ]
    return WorldGraphSnapshot(nodes, edges)


def test_world_graph_helpers_answer_overlap_conflict_and_policy_questions() -> None:
    snapshot = _build_graph_snapshot()

    neighborhood = query_world_entity_neighborhood(snapshot, "entity.usa", max_hops=2)
    overlap = query_world_source_overlap(snapshot, "entity.usa", max_hops=1)
    origin = query_world_origin_trace(snapshot, "entity.usa", max_hops=2)
    conflicts = query_world_conflict_neighborhood(snapshot, "entity.usa", max_hops=2)
    impact = query_world_policy_impact(snapshot, "entity.usa", max_hops=2)

    assert {node.node_id for node in neighborhood.nodes} >= {
        "entity.usa",
        "source.worldbank",
        "source.unesco",
        "policy.tax",
    }
    assert {node.node_id for node in overlap.overlapping_sources} == {
        "source.worldbank",
        "source.unesco",
    }
    assert {node.node_id for node in origin.origin_nodes} == {
        "source.worldbank",
        "source.unesco",
    }
    assert {node.node_id for node in conflicts.conflict_nodes} == {"conflict.gdp"}
    assert {node.node_id for node in impact.impacted_nodes} == {"policy.tax"}


def test_world_kuzu_query_builders_encode_conflict_and_policy_filters() -> None:
    conflict_query, conflict_params = build_world_kuzu_conflict_query("entity.usa", max_hops=2)
    origin_query, origin_params = build_world_kuzu_origin_query("entity.usa", max_hops=2)
    impact_query, impact_params = build_world_kuzu_policy_impact_query("entity.usa", max_hops=3)

    assert "CONTAINS 'conflict'" in conflict_query
    assert "origin.kind CONTAINS 'source'" in origin_query
    assert "neighbor.kind CONTAINS 'policy'" in impact_query
    assert conflict_params == {"node_id": "entity.usa"}
    assert origin_params == {"node_id": "entity.usa"}
    assert impact_params == {"node_id": "entity.usa"}


class _FakeKuzuResult:
    def __init__(self, frame: pd.DataFrame) -> None:
        self._frame = frame

    def get_as_df(self) -> pd.DataFrame:
        return self._frame


class _FakeKuzuConnection:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def execute(self, query: str, params: dict[str, object]) -> _FakeKuzuResult:
        self.calls.append((query, params))
        if "UNWIND NODES(path) AS node" in query:
            return _FakeKuzuResult(
                pd.DataFrame(
                    [
                        {
                            "node_id": "entity.usa",
                            "kind": "entity.country",
                            "label": "United States",
                            "artifact_id": None,
                        },
                        {
                            "node_id": "source.worldbank",
                            "kind": "doc_source",
                            "label": "World Bank",
                            "artifact_id": None,
                        },
                        {
                            "node_id": "source.unesco",
                            "kind": "doc_source",
                            "label": "UNESCO",
                            "artifact_id": None,
                        },
                        {
                            "node_id": "policy.tax",
                            "kind": "policy_domain",
                            "label": "Tax Policy",
                            "artifact_id": None,
                        },
                        {
                            "node_id": "conflict.gdp",
                            "kind": "conflict.record",
                            "label": "GDP conflict",
                            "artifact_id": None,
                        },
                    ]
                )
            )
        if "RETURN DISTINCT edge.edge_id AS edge_id" in query:
            return _FakeKuzuResult(
                pd.DataFrame(
                    [
                        {"edge_id": "edge.source.worldbank"},
                        {"edge_id": "edge.source.unesco"},
                        {"edge_id": "edge.policy.tax"},
                        {"edge_id": "edge.conflict.gdp"},
                    ]
                )
            )
        if "WHERE edge.edge_id IN $edge_ids" in query:
            assert params["edge_ids"] == [
                "edge.conflict.gdp",
                "edge.policy.tax",
                "edge.source.unesco",
                "edge.source.worldbank",
            ]
            return _FakeKuzuResult(
                pd.DataFrame(
                    [
                        {
                            "source_id": "source.worldbank",
                            "target_id": "entity.usa",
                            "kind": "source.describes",
                            "predicate_id": None,
                            "tx_time": None,
                            "valid_time": None,
                            "confidence": None,
                            "weight": None,
                            "event_id": None,
                        },
                        {
                            "source_id": "source.unesco",
                            "target_id": "entity.usa",
                            "kind": "source.describes",
                            "predicate_id": None,
                            "tx_time": None,
                            "valid_time": None,
                            "confidence": None,
                            "weight": None,
                            "event_id": None,
                        },
                        {
                            "source_id": "entity.usa",
                            "target_id": "policy.tax",
                            "kind": "policy.impacts",
                            "predicate_id": None,
                            "tx_time": None,
                            "valid_time": None,
                            "confidence": None,
                            "weight": None,
                            "event_id": None,
                        },
                        {
                            "source_id": "entity.usa",
                            "target_id": "conflict.gdp",
                            "kind": "conflict.flagged",
                            "predicate_id": None,
                            "tx_time": None,
                            "valid_time": None,
                            "confidence": None,
                            "weight": None,
                            "event_id": None,
                        },
                    ]
                )
            )
        raise AssertionError(f"Unexpected Kuzu query: {query}")


def test_live_kuzu_helpers_execute_graph_reasoning_queries() -> None:
    conn = _FakeKuzuConnection()

    neighborhood = query_world_kuzu_entity_neighborhood(conn, "entity.usa", max_hops=2)
    overlap = query_world_kuzu_source_overlap(conn, "entity.usa", max_hops=2)
    origin = query_world_kuzu_origin_trace(conn, "entity.usa", max_hops=2)
    conflicts = query_world_kuzu_conflict_neighborhood(conn, "entity.usa", max_hops=2)
    impact = query_world_kuzu_policy_impact(conn, "entity.usa", max_hops=2)

    assert {node.node_id for node in neighborhood.nodes} >= {
        "entity.usa",
        "source.worldbank",
        "source.unesco",
        "policy.tax",
    }
    assert {node.node_id for node in overlap.overlapping_sources} == {
        "source.worldbank",
        "source.unesco",
    }
    assert {node.node_id for node in origin.origin_nodes} == {
        "source.worldbank",
        "source.unesco",
    }
    assert {node.node_id for node in conflicts.conflict_nodes} == {"conflict.gdp"}
    assert {node.node_id for node in impact.impacted_nodes} == {"policy.tax"}
    assert any("UNWIND NODES(path) AS node" in query for query, _ in conn.calls)
    assert any("WHERE edge.edge_id IN $edge_ids" in query for query, _ in conn.calls)


def test_entity_record_scope_id_is_structured_v2_and_ignores_display_names() -> None:
    record = EntityRecord(
        entity_id=" 42",
        canonical_name="Програма підтримки",
        source="registry ",
        aliases=["Support program"],
        namespace="grants",
        name_locale="uk",
        territory="UA",
        valid_from=date(2026, 1, 1),
        valid_until=date(2026, 12, 31),
    )
    expected_payload = json.dumps(
        [
            "registry ",
            "grants",
            " 42",
            "UA",
            "2026-01-01",
            "2026-12-31",
        ],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    expected_scope_id = "entity_scope_v2_" + hashlib.sha256(expected_payload).hexdigest()
    assert record.scope_id == expected_scope_id

    relabeled = record.model_copy(
        update={
            "canonical_name": "Grant assistance",
            "aliases": ["Допомога"],
            "name_locale": "en",
        }
    )
    assert relabeled.scope_id == record.scope_id

    changed_scope_values = [
        {"source": "registry"},
        {"entity_id": "42"},
        {"namespace": "licenses"},
        {"territory": "PL"},
        {"valid_from": date(2026, 2, 1)},
        {"valid_until": date(2026, 11, 30)},
    ]
    for update in changed_scope_values:
        changed = EntityRecord.model_validate(
            {**record.model_dump(), **update},
        )
        assert changed.scope_id != record.scope_id


def test_entity_record_validity_dates_are_inclusive_and_ordered() -> None:
    same_day = EntityRecord(
        entity_id="same-day",
        canonical_name="One day entity",
        source="registry",
        valid_from=date(2026, 5, 1),
        valid_until=date(2026, 5, 1),
    )
    assert same_day.valid_from == same_day.valid_until

    with pytest.raises(ValueError, match="valid_from must not be after valid_until"):
        EntityRecord(
            entity_id="reversed",
            canonical_name="Invalid interval",
            source="registry",
            valid_from=date(2026, 5, 2),
            valid_until=date(2026, 5, 1),
        )


def test_entity_resolver_uses_nfc_unicode_tokens_and_preserves_original_records() -> None:
    composed_name = "Програма міської підтримки"
    left = EntityRecord(
        entity_id="source-a:42",
        canonical_name=composed_name,
        source="source-a",
        namespace="social_programs",
        name_locale="uk",
        territory="UA",
    )
    right = EntityRecord(
        entity_id="source-b:42",
        canonical_name=unicodedata.normalize("NFD", composed_name).upper(),
        source="source-b",
        namespace="social_programs",
        name_locale="uk",
        territory="UA",
    )

    candidate = WeightedEntityMatchResolver().resolve(
        [left, right],
        min_confidence=0.5,
    )[0]

    assert candidate.method == "probabilistic_name_identifier_v2"
    assert candidate.override_status == "candidate"
    assert candidate.match_id == EntityMatchCandidate.build_scoped_match_id(
        left.scope_id,
        right.scope_id,
        method=candidate.method,
    )
    expected_left, expected_right = sorted((left, right), key=lambda record: record.scope_id)
    assert candidate.left_record == expected_left
    assert candidate.right_record == expected_right
    expected_left_name = expected_left.canonical_name
    left.canonical_name = "Later source edit"
    assert candidate.left_record is not None
    assert candidate.left_record.canonical_name == expected_left_name
    name_evidence = next(
        item for item in candidate.evidence if item.evidence_type == "name_similarity"
    )
    assert "міської" in name_evidence.detail
    assert any(item.evidence_type == "scope_binding" for item in candidate.evidence)


def test_entity_resolver_recomputes_scores_but_keeps_translation_stable_match_id() -> None:
    left = EntityRecord(
        entity_id="source-a:program-1",
        canonical_name="Community Support",
        source="source-a",
        namespace="benefits",
        name_locale="en",
        territory="UA",
        identifiers={"program_ref": "stable-17"},
    )
    right = EntityRecord(
        entity_id="source-b:program-9",
        canonical_name="Community Support",
        source="source-b",
        namespace="benefits",
        name_locale="en",
        territory="UA",
        identifiers={"program_ref": "stable-17"},
    )
    resolver = WeightedEntityMatchResolver()
    original = resolver.resolve([left, right], min_confidence=0.5)[0]
    translated_left = left.model_copy(
        update={"canonical_name": "Підтримка громади", "name_locale": "uk"}
    )
    translated_right = right
    translated = resolver.resolve(
        [translated_left, translated_right],
        min_confidence=0.0,
    )[0]

    assert translated.match_id == original.match_id
    assert translated.confidence != original.confidence
    expected_left, expected_right = sorted(
        (translated_left, translated_right), key=lambda record: record.scope_id
    )
    assert translated.left_record == expected_left
    assert translated.right_record == expected_right
    assert translated.method == resolver.method


def test_entity_resolver_uses_custom_threshold_when_recomputing_candidates() -> None:
    records = [
        EntityRecord(
            entity_id="source-a:1",
            canonical_name="Housing support",
            source="source-a",
            identifiers={"registry_id": "shared"},
        ),
        EntityRecord(
            entity_id="source-b:2",
            canonical_name="Housing support",
            source="source-b",
            identifiers={"registry_id": "shared"},
        ),
    ]
    resolver = WeightedEntityMatchResolver()

    ordinary = resolver.resolve(records, min_confidence=0.5)
    strict = resolver.resolve(records, min_confidence=0.91)

    assert len(ordinary) == 1
    assert ordinary[0].confidence == 0.9
    assert strict == []


def test_entity_resolver_marks_cross_territory_similarity_as_conflict() -> None:
    left = EntityRecord(
        entity_id="registry-a:program-1",
        canonical_name="Regional housing allowance",
        source="registry-a",
        namespace="benefits",
        name_locale="en",
        territory="UA",
        identifiers={"program_id": "p-17"},
    )
    right = EntityRecord(
        entity_id="registry-b:program-1",
        canonical_name="Regional housing allowance",
        source="registry-b",
        namespace="benefits",
        name_locale="en",
        territory="PL",
        identifiers={"program_id": "p-17"},
    )

    candidate = WeightedEntityMatchResolver().resolve(
        [left, right],
        min_confidence=0.5,
    )[0]

    assert candidate.resolution_status == "conflict"
    assert candidate.confidence == 0
    assert candidate.override_status == "candidate"
    assert candidate.match_id != EntityMatchCandidate.build_scoped_match_id(
        left.scope_id,
        EntityRecord.model_validate({**right.model_dump(), "territory": "UA"}).scope_id,
        method=candidate.method,
    )
    assert any(
        item.evidence_type == "scope_limit" and "dimension=territory;state=different" in item.detail
        for item in candidate.evidence
    )
    assert any(item.evidence_type == "identity_scope_conflict" for item in candidate.evidence)


def test_entity_resolver_emits_scope_limits_for_unknown_territory() -> None:
    records = [
        EntityRecord(
            entity_id="source-a:program-1",
            canonical_name="Local grant",
            source="source-a",
            namespace="programs",
        ),
        EntityRecord(
            entity_id="source-b:program-2",
            canonical_name="Local grant",
            source="source-b",
            namespace="programs",
        ),
    ]

    candidate = WeightedEntityMatchResolver().resolve(
        records,
        min_confidence=0.5,
    )[0]

    assert candidate.override_status == "candidate"
    assert any(
        item.evidence_type == "scope_limit" and "dimension=territory;state=unknown" in item.detail
        for item in candidate.evidence
    )


def test_entity_resolver_marks_same_source_id_in_distinct_namespaces_conflict() -> None:
    records = [
        EntityRecord(
            entity_id="registry:17",
            canonical_name="Common program",
            source="registry",
            namespace="grants",
            territory="UA",
        ),
        EntityRecord(
            entity_id="registry:17",
            canonical_name="Common program",
            source="registry",
            namespace="licenses",
            territory="UA",
        ),
    ]

    candidates = WeightedEntityMatchResolver().resolve(records, min_confidence=0.5)

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.left_record is not None
    assert candidate.right_record is not None
    assert {candidate.left_record.scope_id, candidate.right_record.scope_id} == {
        item.scope_id for item in records
    }
    assert candidate.left_record.scope_id != candidate.right_record.scope_id
    assert candidate.resolution_status == "conflict"
    assert candidate.confidence == 0
    assert candidate.override_status == "candidate"


def test_entity_resolver_rejects_duplicate_scopes() -> None:
    record = EntityRecord(
        entity_id="source-a:program-1",
        canonical_name="First label",
        source="source-a",
        namespace="programs",
        territory="UA",
    )
    same_scope = record.model_copy(
        update={"canonical_name": "Translated label", "name_locale": "uk"}
    )

    with pytest.raises(ValueError, match="duplicate scopes"):
        WeightedEntityMatchResolver().resolve([record, same_scope])


def test_entity_resolver_uses_inclusive_validity_overlap_and_scoped_ids() -> None:
    left = EntityRecord(
        entity_id="source-a:program-1",
        canonical_name="Housing support",
        source="source-a",
        namespace="programs",
        territory="UA",
        valid_from=date(2026, 1, 1),
        valid_until=date(2026, 5, 31),
    )
    right = EntityRecord(
        entity_id="source-b:program-1",
        canonical_name="Housing support",
        source="source-b",
        namespace="programs",
        territory="UA",
        valid_from=date(2026, 5, 31),
        valid_until=date(2026, 12, 31),
    )
    resolver = WeightedEntityMatchResolver()

    overlapping = resolver.resolve([left, right], min_confidence=0.5)[0]
    right_after = EntityRecord.model_validate(
        {**right.model_dump(), "valid_from": date(2026, 6, 1)}
    )
    disjoint = resolver.resolve([left, right_after], min_confidence=0.5)[0]

    assert any(
        item.evidence_type == "scope_context"
        and "dimension=validity;state=overlap_inclusive" in item.detail
        for item in overlapping.evidence
    )
    assert any(
        item.evidence_type == "scope_limit" and "dimension=validity;state=disjoint" in item.detail
        for item in disjoint.evidence
    )
    assert overlapping.match_id != disjoint.match_id


def test_entity_match_ids_preserve_legacy_builder_and_batch_defaults() -> None:
    method = "probabilistic_name_identifier_v1"
    expected_legacy_id = "entity_match_" + hashlib.sha256(f"a|z|{method}".encode()).hexdigest()[:20]
    actual_legacy_id = EntityMatchCandidate.build_match_id("z", "a", method=method)
    assert actual_legacy_id == expected_legacy_id

    old_payload = {
        "candidates": [
            {
                "match_id": "legacy-match",
                "left_entity_id": "a",
                "right_entity_id": "z",
                "left_source": "source-a",
                "right_source": "source-b",
            }
        ]
    }
    old_batch = EntityMatchBatch.model_validate(old_payload)
    old_candidate = old_batch.candidates[0]
    assert old_batch.method == method
    assert old_candidate.method == method
    assert old_candidate.left_record is None
    assert old_candidate.right_record is None


def test_scoped_match_id_is_order_independent_and_method_bound() -> None:
    left = "entity_scope_v2_" + "a" * 64
    right = "entity_scope_v2_" + "b" * 64
    method = "probabilistic_name_identifier_v2"

    forward = EntityMatchCandidate.build_scoped_match_id(
        left,
        right,
        method=method,
    )
    reverse = EntityMatchCandidate.build_scoped_match_id(
        right,
        left,
        method=method,
    )
    other_method = EntityMatchCandidate.build_scoped_match_id(
        right,
        left,
        method=method + "_other",
    )

    assert forward.startswith("entity_match_v2_")
    assert forward == reverse
    assert forward != other_method


def test_high_similarity_score_is_never_an_accepted_match() -> None:
    shared_tokens = [f"term{index}" for index in range(14)]
    left = EntityRecord(
        entity_id="registry-a:program-1",
        canonical_name=" ".join([*shared_tokens, "leftonly"]),
        source="registry-a",
        namespace="benefits",
        territory="UA",
        identifiers={"program_id": "same"},
        attributes={"area": "urban", "cohort": "youth"},
    )
    right = EntityRecord(
        entity_id="registry-b:program-1",
        canonical_name=" ".join(shared_tokens),
        source="registry-b",
        namespace="benefits",
        territory="UA",
        identifiers={"program_id": "same"},
        attributes={"area": "urban", "cohort": "youth"},
    )

    candidate = WeightedEntityMatchResolver().resolve(
        [left, right],
        min_confidence=0.5,
    )[0]

    assert candidate.confidence == pytest.approx(0.93)
    assert candidate.override_status == "candidate"
