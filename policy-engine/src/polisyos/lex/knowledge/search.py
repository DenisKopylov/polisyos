"""High-level hybrid search API for the legal knowledge graph.

Combines vector similarity search with text matching and optional
graph traversal. This is the main entry point for the rest of the system.

Usage::

from polisyos.common.logger import get_logger
    from polisyos.lex.knowledge.search import LegalKnowledgeGraph

    kg = LegalKnowledgeGraph(
        db_path=Path("data/lex_knowledge/lex_knowledge_graph.duckdb"),
        index_dir=Path("data/lex_knowledge"),
    )
    results = kg.hybrid_search("бюджетний дефіцит", top_k=20)
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import date
from typing import TYPE_CHECKING

from polisyos.common.logger import get_logger
from polisyos.lex.knowledge.store import (
    LegalKnowledgeStore,
    LegalProvisionSearchPage,
    LegalQueryInput,
    LegalQueryProfile,
    LegalQueryProfileError,
)
from polisyos.lex.knowledge.types import (
    LegalDocVersionResult,
    LegalFactResult,
    LegalProvisionResult,
    LegalProvisionSearchFilters,
    LegalProvisionSearchMode,
    LegalProvisionSearchTrace,
    LegalReferenceEdgeResult,
    LegalSearchResult,
    LegalSourceAnchor,
    LegalSourceBundle,
)

if TYPE_CHECKING:
    from pathlib import Path

logger = get_logger(__name__)


class LegalKnowledgeGraph:
    """Read-only access to the legal knowledge graph with hybrid search."""

    def __init__(
        self,
        db_path: Path,
        index_dir: Path,
        *,
        openai_api_key: str | None = None,
        embedding_model: str = "text-embedding-3-large",
        query_encoder: object | None = None,
        query_profile: tuple[LegalQueryProfile, ...] | None = None,
        query_encoder_refusal: LegalQueryProfileError | None = None,
        query_runtime_material_owner: object | None = None,
    ) -> None:
        """Open the graph with optional local encoder and frozen query intent.

        Args:
            db_path: Legal knowledge DuckDB path.
            index_dir: Directory containing selected Legal embedding generations.
            openai_api_key: Deprecated compatibility label; it does not authorize vectors.
            embedding_model: Deprecated compatibility label retained for callers.
            query_encoder: Legacy loaded encoder candidate. Asset compatibility is checked,
                but caller-supplied encoders remain refused for vector admission.
            query_profile: Immutable snapshots captured when this query was requested.
            query_encoder_refusal: Provider refusal deferred until the fresh reader admission.
            query_runtime_material_owner: Legal owner admitted after fresh intent and
                member checks.
        """
        self._store = LegalKnowledgeStore(db_path, index_dir)
        self._openai_api_key = openai_api_key
        self._embedding_model = embedding_model
        if query_encoder_refusal is not None and not isinstance(
            query_encoder_refusal, LegalQueryProfileError
        ):
            raise TypeError("query_encoder_refusal_invalid")
        if query_encoder is not None and query_runtime_material_owner is not None:
            raise TypeError("query_encoder_and_runtime_material_owner_conflict")
        if query_runtime_material_owner is not None:
            from polisyos.data_forge.read_api import legal as legal_read_api

            if type(query_runtime_material_owner) is not legal_read_api.LegalRuntimeMaterialOwner:
                raise TypeError("query_runtime_material_owner_invalid")
        self._query_encoder = query_encoder
        self._query_runtime_material_owner = query_runtime_material_owner
        self._query_profile = query_profile
        self._query_encoder_refusal = query_encoder_refusal
        if (
            self._query_encoder_refusal is None
            and query_encoder is None
            and query_runtime_material_owner is None
        ):
            self._query_encoder_refusal = LegalQueryProfileError("query_encoder_assets_unavailable")
        if query_encoder is None and query_runtime_material_owner is None:
            self._query_profile_error: LegalQueryProfileError | None = self._query_encoder_refusal
        elif query_profile is None:
            self._query_profile_error = LegalQueryProfileError("query_profile_unavailable")
        else:
            self._query_profile_error = self._query_encoder_refusal
        if openai_api_key is not None and query_encoder is None:
            logger.warning(
                "legal_query_profile_unsupported: OpenAI model labels do not bind the "
                "selected local embedding generation; vector search is refused"
            )

    @property
    def query_profile_error(self) -> LegalQueryProfileError | None:
        """Return the legacy latest-query refusal; concurrent callers use same-call status."""
        return self._query_profile_error

    # ------------------------------------------------------------------
    # Embedding helper
    # ------------------------------------------------------------------

    def _get_query_input(self, query: str) -> LegalQueryInput:
        """Bind raw query text to the configured encoder candidate and intent."""
        if (
            self._query_encoder is None
            and self._query_runtime_material_owner is None
            and self._query_profile is None
        ):
            error = self._query_encoder_refusal or LegalQueryProfileError(
                "query_encoder_assets_unavailable"
            )
            self._query_profile_error = error
            raise error
        if self._query_profile is None:
            error = LegalQueryProfileError("query_profile_unavailable")
            self._query_profile_error = error
            raise error
        self._query_profile_error = self._query_encoder_refusal
        return LegalQueryInput(
            text=query,
            encoder=self._query_encoder,
            profile=self._query_profile,
            runtime_refusal=self._query_encoder_refusal,
            runtime_material_owner=self._query_runtime_material_owner,
        )

    def _record_query_profile_error(self, error: LegalQueryProfileError) -> None:
        """Keep a typed refusal available to consumers that choose text fallback."""
        self._query_profile_error = error

    # ------------------------------------------------------------------
    # Search methods
    # ------------------------------------------------------------------

    def search_entities(
        self,
        query: str,
        *,
        top_k: int = 10,
        min_similarity: float = 0.3,
    ) -> list[LegalSearchResult]:
        """Vector similarity search on entities."""
        try:
            return self._store.search_entities_by_vector(
                self._get_query_input(query),
                top_k=top_k,
                min_similarity=min_similarity,
            )
        except LegalQueryProfileError as exc:
            self._record_query_profile_error(exc)
            raise

    def search_facts(
        self,
        query: str,
        *,
        top_k: int = 20,
        min_similarity: float = 0.3,
        trust_tier: str | None = "grounded_fact",
        jurisdiction: str | None = None,
        domain: str | None = None,
        as_of: str | None = None,
        legal_unit_subtype: str | None = None,
        route_class: str | None = None,
        include_candidates: bool = False,
        min_fused_confidence: float | None = None,
        quality_band: str | None = None,
    ) -> list[LegalFactResult]:
        """Vector similarity search on facts."""
        try:
            return self._store.search_facts_by_vector(
                self._get_query_input(query),
                top_k=top_k,
                min_similarity=min_similarity,
                trust_tier=trust_tier,
                jurisdiction=jurisdiction,
                domain=domain,
                as_of=as_of,
                legal_unit_subtype=legal_unit_subtype,
                route_class=route_class,
                include_candidates=include_candidates,
                min_fused_confidence=min_fused_confidence,
                quality_band=quality_band,
            )
        except LegalQueryProfileError as exc:
            self._record_query_profile_error(exc)
            raise

    def search_provisions(
        self,
        query: str,
        *,
        top_k: int = 10,
        min_similarity: float = 0.3,
        legal_unit_subtype: str | None = None,
        route_class: str | None = None,
    ) -> list[LegalProvisionResult]:
        """Keep the legacy semantic list surface for existing callers."""
        trace = self.search_provisions_trace(
            query,
            mode="semantic",
            top_k=top_k,
            min_similarity=min_similarity,
            legal_unit_subtype=legal_unit_subtype,
            route_class=route_class,
        )
        if trace.status == "unavailable":
            error = self.query_profile_error
            if error is not None:
                raise error
            raise LegalQueryProfileError(
                trace.limitations[0] if trace.limitations else "provision_search_unavailable"
            )
        return list(trace.results)

    def search_provisions_trace(
        self,
        query: str,
        *,
        mode: LegalProvisionSearchMode = "semantic",
        top_k: int = 10,
        min_similarity: float = 0.3,
        jurisdiction: str | None = None,
        as_of: str | None = None,
        provision_type: str | None = None,
        legal_unit_subtype: str | None = None,
        route_class: str | None = None,
    ) -> LegalProvisionSearchTrace:
        """Return provision candidates with a bounded replay trace and explicit residual.

        Search results are candidates only. This API never establishes that a provision is
        current, applicable, authoritative, or absent from the corpus.
        """
        raw_query = query if isinstance(query, str) else str(query)
        if mode == "exact_reference":
            normalized_query = raw_query.strip()
        else:
            normalized_query = " ".join(raw_query.split()).lower()
        normalized_as_of = as_of
        if as_of is not None:
            try:
                normalized_as_of = date.fromisoformat(as_of).isoformat()
            except (TypeError, ValueError):
                normalized_as_of = as_of
        filters = LegalProvisionSearchFilters(
            jurisdiction=jurisdiction.strip().upper() if jurisdiction is not None else None,
            as_of=normalized_as_of,
            provision_type=provision_type.strip().lower() if provision_type is not None else None,
            legal_unit_subtype=legal_unit_subtype.strip().lower()
            if legal_unit_subtype is not None
            else None,
            route_class=route_class.strip().lower() if route_class is not None else None,
        )
        if type(top_k) is not int or top_k < 0:
            raise LegalQueryProfileError("provision_top_k_invalid")
        if mode not in {"exact_reference", "literal_text", "explicit_pattern", "semantic"}:
            raise LegalQueryProfileError("provision_search_mode_invalid")
        try:
            threshold = float(min_similarity)
        except (TypeError, ValueError) as exc:
            if mode == "semantic":
                raise LegalQueryProfileError("provision_similarity_threshold_invalid") from exc
            threshold = 0.3
        if mode == "semantic" and (not math.isfinite(threshold) or not 0.0 <= threshold <= 1.0):
            raise LegalQueryProfileError("provision_similarity_threshold_invalid")
        encoder_version: str | None = None
        generation_id: str | None = None
        page: LegalProvisionSearchPage | None = None
        limitation: str | None = None
        if mode == "semantic":
            try:
                query_input = self._get_query_input(raw_query)
                page = self._store.search_provisions_by_vector_page(
                    query_input,
                    top_k=top_k,
                    min_similarity=threshold,
                    jurisdiction=jurisdiction,
                    as_of=normalized_as_of,
                    provision_type=provision_type,
                    legal_unit_subtype=legal_unit_subtype,
                    route_class=route_class,
                )
            except LegalQueryProfileError as exc:
                self._record_query_profile_error(exc)
                limitation = exc.code
        elif mode in {"exact_reference", "literal_text", "explicit_pattern"}:
            try:
                page = self._store.search_provisions_by_text(
                    raw_query,
                    mode=mode,
                    top_k=top_k,
                    jurisdiction=jurisdiction,
                    as_of=normalized_as_of,
                    provision_type=provision_type,
                    legal_unit_subtype=legal_unit_subtype,
                    route_class=route_class,
                )
            except LegalQueryProfileError as exc:
                limitation = exc.code
        else:
            limitation = "provision_search_mode_invalid"

        if page is not None:
            encoder_version = page.encoder_version
            generation_id = page.generation_id
            index_snapshot_id = page.snapshot_id
            snapshot_binding = page.snapshot_binding
            candidate_total = page.candidate_total
            candidate_count_basis = page.candidate_count_basis
            results = page.results
            remainder_status = page.remainder_status
            status = page.status
            limitations = page.limitations
            remaining_candidates = (
                max(0, candidate_total - len(results))
                if candidate_total is not None and page.remainder_status == "exact"
                else (None if candidate_total is None else max(0, candidate_total - len(results)))
            )
        else:
            index_snapshot_id = None
            snapshot_binding = "not_established"
            candidate_total = None
            candidate_count_basis = "unknown"
            results = ()
            remainder_status = "unknown"
            status = "unavailable"
            limitations = (limitation or "provision_search_unavailable",)
            remaining_candidates = None

        rule_version = "lex.provision_search.v1"
        replay_payload = {
            "mode": mode,
            "normalized_query": normalized_query,
            "filters": filters.model_dump(mode="json"),
            "index_snapshot_id": index_snapshot_id,
            "snapshot_binding": snapshot_binding,
            "generation_id": generation_id,
            "encoder_version": encoder_version,
            "rule_version": rule_version,
            "min_similarity": threshold if mode == "semantic" else None,
            "top_k": top_k,
            "candidate_count_basis": candidate_count_basis,
            "status": status,
            "limitations": limitations,
        }
        replay_key = hashlib.sha256(
            json.dumps(
                replay_payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
        return LegalProvisionSearchTrace(
            mode=mode,
            query=raw_query,
            normalized_query=normalized_query,
            filters=filters,
            index_snapshot_id=index_snapshot_id,
            snapshot_binding=snapshot_binding,
            generation_id=generation_id,
            rule_version=rule_version,
            encoder_version=encoder_version,
            min_similarity=threshold if mode == "semantic" else None,
            top_k=top_k,
            candidate_total=candidate_total,
            candidate_count_basis=candidate_count_basis,
            returned_total=len(results),
            remaining_candidates=remaining_candidates,
            remainder_status=remainder_status,
            status=status,
            limitations=tuple(limitations),
            replay_key=replay_key,
            results=tuple(results),
        )

    def text_search(
        self,
        query: str,
        *,
        top_k: int = 20,
        trust_tier: str | None = "grounded_fact",
        jurisdiction: str | None = None,
        domain: str | None = None,
        as_of: str | None = None,
        legal_unit_subtype: str | None = None,
        route_class: str | None = None,
        include_candidates: bool = False,
        min_fused_confidence: float | None = None,
        quality_band: str | None = None,
    ) -> list[LegalFactResult]:
        """Full-text search on fact_text using DuckDB ILIKE."""
        return self._store.text_search_facts(
            query,
            top_k=top_k,
            trust_tier=trust_tier,
            jurisdiction=jurisdiction,
            domain=domain,
            as_of=as_of,
            legal_unit_subtype=legal_unit_subtype,
            route_class=route_class,
            include_candidates=include_candidates,
            min_fused_confidence=min_fused_confidence,
            quality_band=quality_band,
        )

    def search_facts_by_action(
        self,
        action_canon: str,
        *,
        top_k: int = 50,
        trust_tier: str | None = "normative_fact",
        jurisdiction: str | None = None,
        domain: str | None = None,
        as_of: str | None = None,
        legal_unit_subtype: str | None = None,
        route_class: str | None = None,
        include_candidates: bool = False,
        min_fused_confidence: float | None = None,
        quality_band: str | None = None,
    ) -> list[LegalFactResult]:
        """Structured retrieval by canonical action."""
        return self._store.search_facts_by_action(
            action_canon,
            top_k=top_k,
            trust_tier=trust_tier,
            jurisdiction=jurisdiction,
            domain=domain,
            as_of=as_of,
            legal_unit_subtype=legal_unit_subtype,
            route_class=route_class,
            include_candidates=include_candidates,
            min_fused_confidence=min_fused_confidence,
            quality_band=quality_band,
        )

    def search_facts_with_threshold(
        self,
        metric: str,
        *,
        top_k: int = 50,
        trust_tier: str | None = "normative_fact",
        jurisdiction: str | None = None,
        domain: str | None = None,
        as_of: str | None = None,
        legal_unit_subtype: str | None = None,
        route_class: str | None = None,
        include_candidates: bool = False,
        min_fused_confidence: float | None = None,
        quality_band: str | None = None,
    ) -> list[LegalFactResult]:
        """Structured retrieval by threshold metric."""
        return self._store.search_facts_with_threshold(
            metric,
            top_k=top_k,
            trust_tier=trust_tier,
            jurisdiction=jurisdiction,
            domain=domain,
            as_of=as_of,
            legal_unit_subtype=legal_unit_subtype,
            route_class=route_class,
            include_candidates=include_candidates,
            min_fused_confidence=min_fused_confidence,
            quality_band=quality_band,
        )

    def find_legal_constraints(
        self,
        *,
        query: str | None = None,
        top_k: int = 50,
        jurisdiction: str | None = None,
        domain: str | None = None,
        as_of: str | None = None,
        legal_unit_subtype: str | None = None,
        route_class: str | None = None,
        min_fused_confidence: float | None = None,
        quality_band: str | None = None,
    ) -> list[LegalFactResult]:
        """Retrieve high-trust legal constraints for governance and foundry."""
        return self._store.find_constraints(
            query=query,
            top_k=top_k,
            jurisdiction=jurisdiction,
            domain=domain,
            as_of=as_of,
            legal_unit_subtype=legal_unit_subtype,
            route_class=route_class,
            min_fused_confidence=min_fused_confidence,
            quality_band=quality_band,
        )

    def get_applicable_norms(
        self,
        *,
        domain: str | None = None,
        jurisdiction: str | None = None,
        as_of: str | None = None,
        top_k: int = 100,
        legal_unit_subtype: str | None = None,
        route_class: str | None = None,
        min_fused_confidence: float | None = None,
        quality_band: str | None = None,
    ) -> list[LegalFactResult]:
        """Retrieve high-trust norms filtered by domain/jurisdiction/time."""
        return self._store.get_applicable_norms(
            domain=domain,
            jurisdiction=jurisdiction,
            as_of=as_of,
            top_k=top_k,
            legal_unit_subtype=legal_unit_subtype,
            route_class=route_class,
            min_fused_confidence=min_fused_confidence,
            quality_band=quality_band,
        )

    def hybrid_search_with_status(
        self,
        query: str,
        *,
        top_k: int = 20,
        vector_weight: float = 0.7,
        text_weight: float = 0.3,
        trust_tier: str | None = "grounded_fact",
        jurisdiction: str | None = None,
        domain: str | None = None,
        as_of: str | None = None,
        legal_unit_subtype: str | None = None,
        route_class: str | None = None,
        include_candidates: bool = False,
        min_fused_confidence: float | None = None,
        quality_band: str | None = None,
    ) -> tuple[list[LegalFactResult], LegalQueryProfileError | None]:
        """Combined vector + text search with score fusion.

        Return the retrieval result and its typed vector outcome together so
        concurrent callers cannot exchange status through shared graph state.
        """
        text_results = self._store.text_search_facts(
            query,
            top_k=top_k * 2,
            trust_tier=trust_tier,
            jurisdiction=jurisdiction,
            domain=domain,
            as_of=as_of,
            legal_unit_subtype=legal_unit_subtype,
            route_class=route_class,
            include_candidates=include_candidates,
            min_fused_confidence=min_fused_confidence,
            quality_band=quality_band,
        )

        try:
            query_input = self._get_query_input(query)
            vector_results = self._store.search_facts_by_vector(
                query_input,
                top_k=top_k * 2,
                min_similarity=0.2,
                trust_tier=trust_tier,
                jurisdiction=jurisdiction,
                domain=domain,
                as_of=as_of,
                legal_unit_subtype=legal_unit_subtype,
                route_class=route_class,
                include_candidates=include_candidates,
                min_fused_confidence=min_fused_confidence,
                quality_band=quality_band,
            )
        except LegalQueryProfileError as exc:
            self._record_query_profile_error(exc)
            return text_results[:top_k], exc

        # Score fusion: merge by fact_id
        scores: dict[str, float] = {}
        fact_map: dict[str, LegalFactResult] = {}

        for r in vector_results:
            scores[r.fact_id] = scores.get(r.fact_id, 0.0) + r.similarity * vector_weight
            fact_map[r.fact_id] = r

        for r in text_results:
            scores[r.fact_id] = scores.get(r.fact_id, 0.0) + text_weight
            if r.fact_id not in fact_map:
                fact_map[r.fact_id] = r

        # Sort by fused score
        ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)[:top_k]

        return (
            [
                LegalFactResult(
                    fact_id=fid,
                    subject_name=fact_map[fid].subject_name,
                    predicate=fact_map[fid].predicate,
                    object_name=fact_map[fid].object_name,
                    fact_text=fact_map[fid].fact_text,
                    confidence=fact_map[fid].confidence,
                    norm_type=fact_map[fid].norm_type,
                    action_canon=fact_map[fid].action_canon,
                    norm_type_canon=fact_map[fid].norm_type_canon,
                    condition_text_uk=fact_map[fid].condition_text_uk,
                    exception_text_uk=fact_map[fid].exception_text_uk,
                    procedure_text_uk=fact_map[fid].procedure_text_uk,
                    thresholds_json=fact_map[fid].thresholds_json,
                    source_quote_uk=fact_map[fid].source_quote_uk,
                    trust_tier=fact_map[fid].trust_tier,
                    grounding_status=fact_map[fid].grounding_status,
                    canonical_status=fact_map[fid].canonical_status,
                    reference_resolution_status=fact_map[fid].reference_resolution_status,
                    structure_quality=fact_map[fid].structure_quality,
                    constraint_type_canon=fact_map[fid].constraint_type_canon,
                    legal_unit_subtype=fact_map[fid].legal_unit_subtype,
                    route_class=fact_map[fid].route_class,
                    empty_spo_retry_eligible=fact_map[fid].empty_spo_retry_eligible,
                    audit_miss_prone=fact_map[fid].audit_miss_prone,
                    reference_bearing=fact_map[fid].reference_bearing,
                    threshold_bearing=fact_map[fid].threshold_bearing,
                    fused_confidence=fact_map[fid].fused_confidence,
                    confidence_breakdown_json=fact_map[fid].confidence_breakdown_json,
                    consistency_score=fact_map[fid].consistency_score,
                    hallucination_flags_json=fact_map[fid].hallucination_flags_json,
                    quality_band=fact_map[fid].quality_band,
                    doc_id=fact_map[fid].doc_id,
                    doc_family_id=fact_map[fid].doc_family_id,
                    version_id=fact_map[fid].version_id,
                    jurisdiction=fact_map[fid].jurisdiction,
                    top_domain=fact_map[fid].top_domain,
                    effective_from=fact_map[fid].effective_from,
                    effective_to=fact_map[fid].effective_to,
                    temporal_state=fact_map[fid].temporal_state,
                    temporal_resolution_status=fact_map[fid].temporal_resolution_status,
                    temporal_source_scope=fact_map[fid].temporal_source_scope,
                    temporal_source_kind=fact_map[fid].temporal_source_kind,
                    temporal_confidence=fact_map[fid].temporal_confidence,
                    temporal_provenance_json=fact_map[fid].temporal_provenance_json,
                    doc_name=fact_map[fid].doc_name,
                    doc_reestr_code=fact_map[fid].doc_reestr_code,
                    provision_anchor=fact_map[fid].provision_anchor,
                    provision_citation=fact_map[fid].provision_citation,
                    similarity=score,
                )
                for fid, score in ranked
                if fid in fact_map
            ],
            None,
        )

    def hybrid_search(
        self,
        query: str,
        *,
        top_k: int = 20,
        vector_weight: float = 0.7,
        text_weight: float = 0.3,
        trust_tier: str | None = "grounded_fact",
        jurisdiction: str | None = None,
        domain: str | None = None,
        as_of: str | None = None,
        legal_unit_subtype: str | None = None,
        route_class: str | None = None,
        include_candidates: bool = False,
        min_fused_confidence: float | None = None,
        quality_band: str | None = None,
    ) -> list[LegalFactResult]:
        """Return the legacy list projection of hybrid search."""
        results, query_status = self.hybrid_search_with_status(
            query,
            top_k=top_k,
            vector_weight=vector_weight,
            text_weight=text_weight,
            trust_tier=trust_tier,
            jurisdiction=jurisdiction,
            domain=domain,
            as_of=as_of,
            legal_unit_subtype=legal_unit_subtype,
            route_class=route_class,
            include_candidates=include_candidates,
            min_fused_confidence=min_fused_confidence,
            quality_band=quality_band,
        )
        self._query_profile_error = query_status
        return results

    # ------------------------------------------------------------------
    # Graph methods (delegated)
    # ------------------------------------------------------------------

    def get_norms_for_entity(
        self,
        entity_id: str,
        *,
        trust_tier: str | None = "grounded_fact",
        jurisdiction: str | None = None,
        domain: str | None = None,
        as_of: str | None = None,
        include_candidates: bool = False,
    ) -> list[LegalFactResult]:
        """All facts where entity is subject or object."""
        return self._store.get_facts_for_entity(
            entity_id,
            trust_tier=trust_tier,
            jurisdiction=jurisdiction,
            domain=domain,
            as_of=as_of,
            include_candidates=include_candidates,
        )

    def find_related_entities(
        self,
        entity_id: str,
        *,
        max_hops: int = 2,
        max_results: int = 50,
        trust_tier: str | None = "grounded_fact",
        include_candidates: bool = False,
    ) -> list[tuple[LegalSearchResult, str, int]]:
        """Graph traversal: find entities connected via facts."""
        return self._store.find_related_entities(
            entity_id,
            max_hops=max_hops,
            max_results=max_results,
            trust_tier=trust_tier,
            include_candidates=include_candidates,
        )

    def load_provisions_by_anchor(
        self,
        doc_id: str,
        anchors: list[str],
    ) -> list[LegalSourceAnchor]:
        return self._store.load_provisions_by_anchor(doc_id, anchors)

    def load_doc_version_chain(
        self,
        *,
        doc_id: str | None = None,
        doc_family_id: str | None = None,
    ) -> list[LegalDocVersionResult]:
        return self._store.load_doc_version_chain(doc_id=doc_id, doc_family_id=doc_family_id)

    def load_appendix_context(
        self,
        doc_id: str,
        anchor: str,
        *,
        max_depth: int = 4,
    ) -> list[str]:
        return self._store.load_appendix_context(doc_id, anchor, max_depth=max_depth)

    def expand_reference_neighborhood(
        self,
        *,
        doc_id: str,
        anchors: list[str],
        max_hops: int = 2,
    ) -> list[LegalReferenceEdgeResult]:
        return self._store.expand_reference_neighborhood(
            doc_id=doc_id,
            anchors=anchors,
            max_hops=max_hops,
        )

    def load_source_bundle(
        self,
        *,
        doc_id: str,
        anchors: list[str],
        version_id: str | None = None,
        max_reference_hops: int = 2,
        candidate_fact_ids: list[str] | None = None,
        candidate_provision_ids: list[str] | None = None,
    ) -> LegalSourceBundle | None:
        return self._store.load_source_bundle(
            doc_id=doc_id,
            anchors=anchors,
            version_id=version_id,
            max_reference_hops=max_reference_hops,
            candidate_fact_ids=candidate_fact_ids,
            candidate_provision_ids=candidate_provision_ids,
        )

    def get_versioned_source_refs(
        self,
        *,
        doc_id: str | None = None,
        doc_family_id: str | None = None,
    ) -> list[LegalDocVersionResult]:
        return self.load_doc_version_chain(doc_id=doc_id, doc_family_id=doc_family_id)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        self._store.close()
