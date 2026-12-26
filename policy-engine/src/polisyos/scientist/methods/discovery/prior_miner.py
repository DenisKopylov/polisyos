"""Academic prior mining narrowed by discovery priors."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.artifacts import ArtifactRef, ArtifactStore
from polisyos.data_forge.read_api.academic import (
    ScholarKnowledgeStore,
    SKGQuery,
    load_academic_vector_search_selection,
)
from polisyos.ir.analytics.cross_graph import (
    EvidenceSourceKind,
    EvidenceSourceState,
)
from polisyos.scientist.evidence.sources import (
    build_path_source_status,
    update_source_status,
)
from polisyos.scientist.methods.discovery.priors import (
    GraphPriorBundle,
    PriorKnowledgeBundle,
    PriorKnowledgeSupport,
)

if TYPE_CHECKING:
    from polisyos.data_forge.read_api.academic import PreparedSKGRead


class PriorMinerConfig(BaseModel):
    """Runtime configuration for academic prior mining."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    academic_db_path: str | None = None
    academic_index_dir: str | None = None
    min_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    limit: int = Field(default=256, ge=1)
    domain: str | None = None
    support_mode: str = Field(default="hybrid", min_length=1)


class PriorMiner:
    """Mine academic support rows for discovery-selected prior edges."""

    def __init__(
        self,
        *,
        config: PriorMinerConfig | None = None,
    ) -> None:
        self._config = config or PriorMinerConfig()

    @property
    def config(self) -> PriorMinerConfig:
        return self._config

    def mine(
        self,
        bundle: GraphPriorBundle,
        *,
        prepared_read: PreparedSKGRead | None = None,
        search_selection_ref: ArtifactRef | None = None,
        search_store: ArtifactStore | None = None,
    ) -> PriorKnowledgeBundle:
        target_edge_keys = _target_edge_keys(bundle)
        academic_status = build_path_source_status(
            EvidenceSourceKind.ACADEMIC,
            self._config.academic_db_path,
            detail="discovery_prior_mining",
        )
        if not target_edge_keys:
            return PriorKnowledgeBundle(
                query_edge_keys=[],
                source_statuses={"academic": academic_status},
                warnings=["no_target_edges_for_prior_mining"],
                metadata={"build_status": "no_target_edges"},
            )

        db_path = str(self._config.academic_db_path or "").strip()
        if not db_path:
            return PriorKnowledgeBundle(
                status="degraded",
                query_edge_keys=sorted(target_edge_keys),
                unresolved_edges=sorted(target_edge_keys),
                source_statuses={"academic": academic_status},
                warnings=["academic_db_path_not_configured"],
                metadata={"build_status": "missing_academic_db_path"},
            )

        if academic_status.status is EvidenceSourceState.MISSING_PATH:
            return PriorKnowledgeBundle(
                status="degraded",
                query_edge_keys=sorted(target_edge_keys),
                unresolved_edges=sorted(target_edge_keys),
                source_statuses={"academic": academic_status},
                warnings=[f"academic_db_path_missing:{db_path}"],
                metadata={
                    "build_status": "missing_academic_db_path_on_disk",
                    "academic_db_path": db_path,
                },
            )

        index_dir = str(self._config.academic_index_dir or "").strip() or None
        search_selection = None
        if search_selection_ref is not None or search_store is not None:
            if (
                search_selection_ref is None
                or search_store is None
                or prepared_read is None
                or not index_dir
            ):
                raise ValueError("academic_search_selection_replay_inputs_required")
            search_selection = load_academic_vector_search_selection(
                search_store,
                search_selection_ref,
            )
            search_reader = ScholarKnowledgeStore(Path(db_path), Path(index_dir))
            try:
                search_reader.verify_vector_search_selection(
                    search_selection,
                    prepared_read=prepared_read,
                )
            finally:
                search_reader.close()

        query: SKGQuery | None = None
        owns_query = False
        search_skg_query_fingerprints: tuple[str, ...] = ()
        try:
            if prepared_read is not None:
                if not prepared_read.matches_path(db_path):
                    raise ValueError("prepared_skg_read_source_path_mismatch")
                query = prepared_read.query
            else:
                query = SKGQuery(
                    db_path=Path(db_path),
                    index_dir=Path(index_dir or "."),
                )
                owns_query = True
            variables = sorted(
                {node for edge_key in target_edge_keys for node in _edge_nodes(edge_key)}
            )
            query_marker = (
                prepared_read.query_execution_marker()
                if search_selection is not None and prepared_read is not None
                else None
            )
            rows = query.query_prior_for_variables(
                variables,
                min_confidence=self._config.min_confidence,
                limit=self._config.limit,
                domain=self._config.domain,
                edge_layer=self._config.support_mode,
            )
            version_id = query.latest_skg_version_id()
            snapshot_ref = query.skg_snapshot_ref(version_id=version_id)
            if search_selection is not None and (
                prepared_read is None
                or not prepared_read.source_generation_matches()
                or version_id != search_selection.source_version_id
                or snapshot_ref != search_selection.source_snapshot_ref
            ):
                raise ValueError("academic_search_selection_source_changed_during_prior_query")
            if query_marker is not None and prepared_read is not None:
                search_skg_query_fingerprints = prepared_read.query_fingerprints_since(query_marker)
                if not search_skg_query_fingerprints:
                    raise ValueError("academic_search_selection_prior_query_trace_missing")
        except Exception as exc:
            failed_status = update_source_status(
                academic_status,
                state=EvidenceSourceState.QUERY_FAILED,
                detail=f"{type(exc).__name__}:{exc}",
                warnings=[f"academic_prior_query_failed:{type(exc).__name__}:{exc}"],
            )
            return PriorKnowledgeBundle(
                status="degraded",
                query_edge_keys=sorted(target_edge_keys),
                unresolved_edges=sorted(target_edge_keys),
                source_statuses={"academic": failed_status},
                warnings=[f"academic_prior_query_failed:{type(exc).__name__}:{exc}"],
                metadata={
                    "build_status": "skg_query_failed",
                    "academic_db_path": db_path,
                },
            )
        finally:
            if owns_query and query is not None:
                query.close()

        support_rows: list[PriorKnowledgeSupport] = []
        matched_keys: set[str] = set()
        selected_work_ids = (
            {result.id for result in search_selection.results}
            if search_selection is not None
            else None
        )
        for row in rows:
            edge_key = _row_edge_key(row)
            if edge_key not in target_edge_keys:
                continue
            article_refs = _distinct_refs(_row_string_list(row, "article_refs"))
            if selected_work_ids is not None:
                article_refs = [ref for ref in article_refs if ref in selected_work_ids]
                if not article_refs:
                    continue
            else:
                # A search hit identifies a paper, not a reconciled causal edge.
                # Keep it on the active disambiguation plan until reconciliation.
                matched_keys.add(edge_key)
            declared_article_count = _row_int(row, "n_articles")
            bounded_article_count = (
                min(declared_article_count, len(article_refs)) if article_refs else 0
            )
            search_subset_unreconciled = search_selection is not None
            support_rows.append(
                PriorKnowledgeSupport(
                    edge_key=edge_key,
                    src=_row_string(row, "src"),
                    dst=_row_string(row, "dst"),
                    direction=(
                        "not_established"
                        if search_subset_unreconciled
                        else _row_string(row, "direction", default="mixed")
                    ),
                    confidence=(
                        None if search_subset_unreconciled else _row_float(row, "confidence")
                    ),
                    confidence_status=(
                        "not_established" if search_subset_unreconciled else "candidate"
                    ),
                    n_articles=bounded_article_count,
                    evidence_strength=(
                        _row_string(row, "evidence_strength")
                        if not search_subset_unreconciled
                        and row.get("evidence_strength") is not None
                        else None
                    ),
                    evidence_strength_status=(
                        "not_established"
                        if search_subset_unreconciled
                        else _row_string(
                            row,
                            "evidence_strength_status",
                            default=(
                                "candidate"
                                if row.get("evidence_strength") is not None
                                else "not_established"
                            ),
                        )
                    ),
                    support_scope=(
                        "hnsw_selected_subset_unreconciled"
                        if search_subset_unreconciled
                        else "whole_skg_edge_summary_candidate"
                    ),
                    independence_status="not_established",
                    candidate_layer=_row_string(
                        row,
                        "candidate_layer",
                        default=self._config.support_mode,
                    ),
                    article_refs=article_refs,
                    quality_signals={}
                    if search_subset_unreconciled
                    else _row_object_map(row, "quality_signals"),
                    metadata={
                        "domain": self._config.domain,
                        "support_mode": self._config.support_mode,
                        "declared_n_articles": declared_article_count,
                        "distinct_article_ref_count": len(article_refs),
                        "article_count_basis": (
                            "selected_search_result_intersection"
                            if search_subset_unreconciled
                            else ("distinct_article_refs" if article_refs else "not_established")
                        ),
                        "independence_status": "not_established",
                        **(
                            {
                                "search_selection_scope": "matching_hnsw_result_ids",
                                "confidence_scope": "not_established_for_search_subset",
                                "evidence_strength_scope": "not_established_for_search_subset",
                                "confidence_recomputed_for_search_subset": False,
                                "edge_completeness_status": "not_established_for_search_subset",
                            }
                            if search_subset_unreconciled
                            else {}
                        ),
                    },
                )
            )

        unresolved = sorted(target_edge_keys - matched_keys)
        provenance_refs = [snapshot_ref] if snapshot_ref else []
        warnings: list[str] = []
        status = "ok"
        if search_selection is not None:
            if search_selection_ref is None:
                raise ValueError("academic_search_selection_ref_missing_after_read")
            provenance_refs.append(str(search_selection_ref.artifact_id))
            if not search_selection.results:
                status = "degraded"
                warnings.append("academic_search_selection_no_results")
            elif not support_rows:
                status = "degraded"
                warnings.append("academic_search_selection_no_prior_overlap")
            else:
                status = "degraded"
                warnings.append("academic_search_subset_edge_summary_not_reconciled")
        academic_status = update_source_status(
            academic_status,
            state=EvidenceSourceState.AVAILABLE,
            provenance_refs=provenance_refs,
            detail="academic_support_loaded",
        )
        return PriorKnowledgeBundle(
            status=status,
            support_mode=f"academic_{self._config.support_mode}",
            query_edge_keys=sorted(target_edge_keys),
            support_rows=support_rows,
            unresolved_edges=unresolved,
            skg_version_id=version_id,
            skg_snapshot_ref=snapshot_ref,
            provenance_refs=provenance_refs,
            source_statuses={"academic": academic_status},
            warnings=warnings,
            metadata={
                "academic_db_path": db_path,
                "academic_index_dir": index_dir,
                "build_status": status,
                "n_support_rows": len(support_rows),
                **(
                    {
                        "search_selection_ref": search_selection_ref.model_dump(mode="json"),
                        "search_selection_query_vector_sha256": (
                            search_selection.query_vector_sha256
                        ),
                        "search_selection_source_snapshot_sha256": (
                            search_selection.source_snapshot_sha256
                        ),
                        "search_selection_generation_id": (
                            search_selection.embedding_generation_id
                        ),
                        "search_selection_result_ids": sorted(selected_work_ids or ()),
                        "search_selection_authority": "candidate",
                        "search_selection_replay": "recomputed",
                        "search_skg_query": {
                            "variables": sorted(
                                {
                                    node
                                    for edge_key in target_edge_keys
                                    for node in _edge_nodes(edge_key)
                                }
                            ),
                            "min_confidence": self._config.min_confidence,
                            "limit": self._config.limit,
                            "domain": self._config.domain,
                            "support_mode": self._config.support_mode,
                            "query_fingerprints": list(search_skg_query_fingerprints),
                            "execution_scope": "prepared_read_connection",
                            "output_record": "prior_support_rows_and_query_edge_keys",
                        },
                    }
                    if search_selection is not None and search_selection_ref is not None
                    else {}
                ),
            },
        )


def _target_edge_keys(bundle: GraphPriorBundle) -> set[str]:
    edge_keys = {edge.edge_key for edge in bundle.required_edges}
    edge_keys.update(edge.edge_key for edge in bundle.high_confidence_edges)
    for disputed in bundle.disputed_edges:
        edge_keys.update(edge.edge_key for edge in disputed.candidate_edges)
    return edge_keys


def _row_edge_key(row: Mapping[str, object]) -> str:
    src = _row_string(row, "src")
    dst = _row_string(row, "dst")
    lag = _row_int(row, "lag")
    return _cached_row_edge_key(src, dst, lag)


@lru_cache(maxsize=4096)
def _cached_row_edge_key(src: str, dst: str, lag: int) -> str:
    edge_key = f"{src}->{dst}"
    if lag != 0:
        return f"{edge_key}@lag={lag}"
    return edge_key


def _edge_nodes(edge_key: str) -> tuple[str, str]:
    base, _, _ = edge_key.partition("@lag=")
    src, _, dst = base.partition("->")
    return src, dst


def _row_string(
    row: Mapping[str, object],
    key: str,
    *,
    default: str = "",
) -> str:
    value = row.get(key)
    normalized = str(value).strip() if value is not None else ""
    return normalized or default


def _row_int(
    row: Mapping[str, object],
    key: str,
    *,
    default: int = 0,
) -> int:
    value = row.get(key)
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return default
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _row_float(
    row: Mapping[str, object],
    key: str,
    *,
    default: float = 0.0,
) -> float:
    value = row.get(key)
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return default
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


def _row_string_list(row: Mapping[str, object], key: str) -> list[str]:
    value = row.get(key)
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    return [str(item) for item in value]


def _distinct_refs(values: Sequence[str]) -> list[str]:
    """Keep each exact article reference once without claiming study independence."""

    distinct: list[str] = []
    seen: set[str] = set()
    for value in values:
        ref = value.strip()
        if not ref or ref in seen:
            continue
        seen.add(ref)
        distinct.append(ref)
    return distinct


def _row_object_map(row: Mapping[str, object], key: str) -> dict[str, object]:
    value = row.get(key)
    if not isinstance(value, Mapping):
        return {}
    return {str(item_key): item_value for item_key, item_value in value.items()}


__all__ = [
    "PriorMiner",
    "PriorMinerConfig",
]
