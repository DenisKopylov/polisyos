"""
Metric search engine with explainable semantic fallback.

Resolves fuzzy user queries into validated MetricBinding objects while exposing
the ranked search plan that led to each candidate.
"""

from __future__ import annotations

import base64
import hashlib
import heapq
import json
import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from polisyos.common.logger import logger

from .binding import MetricBinding
from .semantic import SemanticCatalogIndex, SemanticSearchMatch

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from .contract import DataContract
    from .source_bindings import MetricSourceMapping


_DEFAULT_MAX_RESULTS = 5
DEFAULT_CATALOG_SEARCH_PAGE_SIZE = 25
MAX_METRIC_SEARCH_CURSOR_CHARS = 2_048
MAX_CATALOG_SEARCH_CURSOR_CHARS = 4_096


@dataclass
class SearchResult:
    """
    Result of a metric search with confidence scoring.

    Attributes:
        binding: The MetricBinding for this result
        contract: The underlying DataContract
        confidence: Match confidence (0.0 to 1.0)
        matched_alias: The alias that matched the query
        is_deprecated: Whether this metric is deprecated
        route: semantic / lexical search route used for this result
        explanations: Human-readable reasons supporting the ranking
        score_breakdown: Per-route score components
        vector_metadata: Embedding metadata for semantic matches
    """

    binding: MetricBinding
    contract: DataContract
    confidence: float
    matched_alias: str | None = None
    is_deprecated: bool = False
    route: str = "lexical"
    explanations: tuple[str, ...] = ()
    score_breakdown: dict[str, float] = field(default_factory=dict)
    vector_metadata: dict[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Set deprecated flag from contract."""

        self.is_deprecated = self.contract.deprecated


@dataclass
class SearchResponse:
    """One ranked page from an explainable metric search.

    Attributes:
        results: List of search results, sorted by confidence (descending)
        needs_disambiguation: Whether the ranked candidates require clarification
        query: The original query string
        total_candidates: Number of contracts in the supplied catalog
        plan_steps: Explainable ordered search-plan steps
        matching_candidates: Exact count in the declared coverage scope when complete
        search_reach: Whether the declared route traversed its complete scope
        results_reach: Whether this response is the full result set or a page
            within the set. A terminal suffix page is partial even when it has
            no further cursor; matching_candidates remains the full denominator.
        next_cursor: Query- and catalog-bound continuation for another page
        coverage_scope: Candidate population covered by the declared route
    """

    results: list[SearchResult]
    needs_disambiguation: bool
    query: str
    total_candidates: int = 0
    plan_steps: list[dict[str, object]] = field(default_factory=list)
    matching_candidates: int | None = None
    search_reach: Literal["complete", "partial", "unknown"] = "unknown"
    results_reach: Literal["complete", "partial", "unknown"] = "unknown"
    next_cursor: str | None = None
    page_offset: int = 0
    catalog_scope: Literal["provided_contracts"] = "provided_contracts"
    coverage_scope: Literal["none", "exact_alias", "semantic", "lexical"] = "none"

    def __post_init__(self) -> None:
        """Reject a page that claims the full set after a continuation."""
        if self.next_cursor is not None and self.results_reach == "complete":
            raise ValueError("complete_metric_search_page_cannot_have_cursor")
        if self.search_reach != "complete" and self.results_reach == "complete":
            raise ValueError("incomplete_metric_search_cannot_have_complete_results")
        if self.page_offset > 0 and self.results_reach == "complete":
            raise ValueError("metric_search_suffix_cannot_be_complete")

    @property
    def best_match(self) -> SearchResult | None:
        """Return the highest-confidence result, if any."""

        return self.results[0] if self.results else None

    @property
    def is_ambiguous(self) -> bool:
        """Return whether the displayed results have a near tie."""

        if len(self.results) < 2:
            return False
        return (self.results[0].confidence - self.results[1].confidence) < 0.1


class MetricSearcher:
    """
    Searches for metrics with semantic ranking and lexical fallback.

    If confidence is below threshold, returns needs_disambiguation=True
    rather than making a potentially incorrect guess.
    """

    def __init__(
        self,
        contracts: list[DataContract],
        *,
        bindings: Sequence[MetricSourceMapping] | None = None,
        threshold: float = 0.7,
        max_results: int = _DEFAULT_MAX_RESULTS,
    ) -> None:
        self._contracts: dict[str, DataContract] = {c.metric_id: c for c in contracts}
        self._threshold = threshold
        if type(max_results) is not int or max_results < 1:
            raise ValueError("metric_search_page_size_must_be_positive")
        self._max_results = max_results
        self._bindings: list[MetricSourceMapping] = list(bindings or [])

        self._alias_index: dict[str, list[str]] = {}
        self._build_alias_index(contracts)
        self._semantic_index = SemanticCatalogIndex(contracts, self._bindings)
        self._catalog_revision = self._compute_catalog_revision()

        logger.debug(
            "MetricSearcher initialized with %s contracts, %s unique aliases",
            len(contracts),
            len(self._alias_index),
        )

    @property
    def semantic_index(self) -> SemanticCatalogIndex:
        return self._semantic_index

    @property
    def catalog_revision(self) -> str:
        """Return the immutable snapshot digest used to bind search cursors."""

        return self._catalog_revision

    def refresh_semantic_index(
        self,
        contracts: Sequence[DataContract],
        *,
        bindings: Sequence[MetricSourceMapping] | None = None,
    ) -> list[str]:
        """Refresh the indices and return changed metric IDs.

        An omitted binding set keeps the current enrichment. An explicit set
        replaces it, including when the new set is empty.
        """

        next_contracts = list(contracts)
        self._contracts = {contract.metric_id: contract for contract in next_contracts}
        if bindings is not None:
            self._bindings = list(bindings)
        self._alias_index = {}
        self._build_alias_index(next_contracts)
        changed = self._semantic_index.refresh(next_contracts, self._bindings)
        self._catalog_revision = self._compute_catalog_revision()
        return changed

    def _compute_catalog_revision(self) -> str:
        """Bind cursors to the complete contract and source-binding snapshot."""

        contract_payloads = [
            contract.model_dump(mode="json")
            for contract in sorted(self._contracts.values(), key=lambda item: item.metric_id)
        ]
        binding_payloads = [binding.model_dump(mode="json") for binding in self._bindings]
        binding_payloads.sort(key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False))
        payload = json.dumps(
            {"contracts": contract_payloads, "bindings": binding_payloads},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def _build_alias_index(self, contracts: Sequence[DataContract]) -> None:
        """Build reverse alias -> metric_id mapping."""

        for contract in contracts:
            searchable = [contract.metric_id, contract.display_name.lower(), *contract.aliases]

            last_segment = contract.metric_id.split(".")[-1]
            searchable.append(last_segment)
            searchable.extend(tag.lower() for tag in contract.tags)

            for alias in set(searchable):
                alias_lower = alias.lower().strip()
                if not alias_lower:
                    continue
                if alias_lower not in self._alias_index:
                    self._alias_index[alias_lower] = []
                if contract.metric_id not in self._alias_index[alias_lower]:
                    self._alias_index[alias_lower].append(contract.metric_id)

    def search(
        self,
        query: str,
        *,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> SearchResponse:
        """
        Search for metrics matching query using an explainable plan.

        Search plan:
        1. Exact lexical alias match
        2. Semantic vector ranking across enriched metric documents
        3. Deterministic lexical fuzzy fallback
        """

        page_size = self._max_results if limit is None else limit
        if type(page_size) is not int or page_size < 1:
            raise ValueError("metric_search_page_size_must_be_positive")

        query_lower = query.lower().strip()
        plan_steps: list[dict[str, object]] = []

        if not query_lower:
            if cursor is not None:
                raise ValueError("metric_search_cursor_requires_nonempty_query")
            return SearchResponse(
                results=[],
                needs_disambiguation=True,
                query=query,
                total_candidates=len(self._contracts),
                matching_candidates=None,
                search_reach="unknown",
                results_reach="unknown",
                coverage_scope="none",
                plan_steps=[
                    {
                        "step": "validate_query",
                        "route": "none",
                        "status": "empty_query",
                        "candidate_count": 0,
                    }
                ],
            )

        query_digest = hashlib.sha256(query_lower.encode("utf-8")).hexdigest()
        cursor_data = (
            self._decode_cursor(cursor, query_digest=query_digest, page_size=page_size)
            if cursor is not None
            else None
        )
        page_offset = int(cursor_data["offset"]) if cursor_data is not None else 0
        cursor_rank = (
            (-float(cursor_data["after_confidence"]), str(cursor_data["after_metric_id"]))
            if cursor_data is not None
            else None
        )

        exact_count = len(self._alias_index.get(query_lower, ()))
        plan_steps.append(
            {
                "step": "lexical_exact",
                "route": "lexical",
                "status": "matched" if exact_count else "no_match",
                "candidate_count": exact_count,
            }
        )
        if exact_count == 1:
            exact_result = next(self._iter_exact_alias(query_lower))
            if cursor_data is not None:
                raise ValueError("metric_search_cursor_not_applicable_to_unique_exact_match")
            return SearchResponse(
                results=[exact_result],
                needs_disambiguation=False,
                query=query,
                total_candidates=len(self._contracts),
                plan_steps=plan_steps,
                matching_candidates=1,
                search_reach="complete" if self._contracts else "unknown",
                results_reach="complete" if self._contracts else "unknown",
                coverage_scope="exact_alias",
            )

        semantic_best: SemanticSearchMatch | None = None
        semantic_count = 0
        for match in self._semantic_index.iter_search(query_lower, min_score=0.28):
            semantic_count += 1
            if semantic_best is None or (-match.score, match.metric_id) < (
                -semantic_best.score,
                semantic_best.metric_id,
            ):
                semantic_best = match

        lexical_best: SearchResult | None = None
        lexical_count = 0
        for result in self._iter_fuzzy(query_lower):
            lexical_count += 1
            if lexical_best is None or self._rank_key(result) < self._rank_key(lexical_best):
                lexical_best = result

        semantic_index_complete = self._semantic_index.metric_ids == frozenset(self._contracts)
        plan_steps.append(
            {
                "step": "semantic_rank",
                "route": "semantic",
                "status": "matched" if semantic_count else "no_match",
                "candidate_count": semantic_count if semantic_index_complete else None,
                "enumeration_complete": semantic_index_complete,
                "embedding_model": self._semantic_index.embedding_model,
            }
        )
        plan_steps.append(
            {
                "step": "lexical_fallback",
                "route": "lexical",
                "status": "matched" if lexical_count else "no_match",
                "candidate_count": lexical_count,
            }
        )

        semantic_top = semantic_best.score if semantic_best is not None else 0.0
        lexical_top = lexical_best.confidence if lexical_best is not None else 0.0
        query_token_count = len(self._tokenize(query_lower))
        semantic_best_metric = semantic_best.metric_id if semantic_best is not None else None
        lexical_best_metric = lexical_best.contract.metric_id if lexical_best is not None else None
        prefer_semantic = semantic_top >= 0.33 and (
            semantic_top >= (lexical_top + 0.05)
            or (
                query_token_count >= 4
                and semantic_top >= 0.45
                and semantic_best_metric is not None
                and (
                    semantic_best_metric != lexical_best_metric
                    or semantic_top >= max(lexical_top - 0.02, 0.45)
                )
            )
        )

        if exact_count:
            route = "exact"
            candidates = self._iter_exact_alias(query_lower)
        elif prefer_semantic:
            route = "semantic"
            candidates = self._iter_semantic_results(query_lower)
        else:
            route = "lexical"
            candidates = self._iter_fuzzy(query_lower)

        match_count = 0
        cursor_boundary_seen = cursor_data is None
        cursor_boundary_offset: int | None = None

        def _page_candidates() -> Iterator[SearchResult]:
            nonlocal match_count, cursor_boundary_offset, cursor_boundary_seen
            for result in candidates:
                match_count += 1
                rank = self._rank_key(result)
                if cursor_rank is not None:
                    if rank <= cursor_rank:
                        cursor_boundary_offset = (cursor_boundary_offset or 0) + 1
                    if rank == cursor_rank:
                        cursor_boundary_seen = True
                        continue
                    if rank < cursor_rank:
                        continue
                yield result

        page_window = heapq.nsmallest(
            page_size + 1,
            _page_candidates(),
            key=self._rank_key,
        )
        if cursor_data is not None and not cursor_boundary_seen:
            raise ValueError("metric_search_cursor_boundary_not_in_catalog")
        if cursor_data is not None and cursor_boundary_offset != page_offset:
            raise ValueError("metric_search_cursor_offset_mismatch")
        has_more = len(page_window) > page_size
        results = page_window[:page_size]
        first_page_candidates = (
            heapq.nsmallest(2, self._iter_route(query_lower, route), key=self._rank_key)
            if cursor_data is not None
            else page_window[:2]
        )
        reach = (
            "complete"
            if self._contracts and (route == "exact" or semantic_index_complete)
            else "unknown"
        )
        needs_disambiguation = (
            self._needs_disambiguation(first_page_candidates) or reach == "unknown"
        )

        for result in results:
            if result.is_deprecated:
                logger.warning(
                    "Metric '%s' is deprecated. Consider using '%s' instead.",
                    result.contract.metric_id,
                    result.contract.superseded_by,
                )

        next_cursor = (
            self._encode_cursor(
                query_digest=query_digest,
                after=results[-1],
                page_size=page_size,
                offset=page_offset + len(results),
            )
            if has_more and results
            else None
        )
        return SearchResponse(
            results=results,
            needs_disambiguation=needs_disambiguation or not results,
            query=query,
            total_candidates=len(self._contracts),
            plan_steps=plan_steps,
            matching_candidates=match_count if reach == "complete" else None,
            search_reach=reach,
            results_reach=(
                "unknown"
                if reach == "unknown"
                else "partial"
                if has_more or page_offset > 0
                else "complete"
            ),
            next_cursor=next_cursor,
            page_offset=page_offset,
            coverage_scope=(
                "exact_alias"
                if route == "exact"
                else "semantic"
                if route == "semantic"
                else "lexical"
            ),
        )

    @staticmethod
    def _rank_key(result: SearchResult) -> tuple[float, str]:
        return (-result.confidence, result.binding.metric_id)

    def _encode_cursor(
        self,
        *,
        query_digest: str,
        after: SearchResult,
        page_size: int,
        offset: int,
    ) -> str:
        payload = {
            "version": "metric-search-page.v1",
            "catalog_revision": self._catalog_revision,
            "query_sha256": query_digest,
            "page_size": page_size,
            "offset": offset,
            "after_confidence": after.confidence,
            "after_metric_id": after.binding.metric_id,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        if len(encoded) > MAX_METRIC_SEARCH_CURSOR_CHARS:
            raise ValueError("metric_search_cursor_too_large")
        return encoded

    def _decode_cursor(
        self,
        cursor: str,
        *,
        query_digest: str,
        page_size: int,
    ) -> dict[str, object]:
        if (
            not isinstance(cursor, str)
            or not cursor
            or len(cursor) > MAX_METRIC_SEARCH_CURSOR_CHARS
        ):
            raise ValueError("metric_search_cursor_invalid")
        try:
            padded = cursor + "=" * (-len(cursor) % 4)
            raw = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
            payload = json.loads(raw)
        except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("metric_search_cursor_invalid") from exc
        expected = {
            "version",
            "catalog_revision",
            "query_sha256",
            "page_size",
            "offset",
            "after_confidence",
            "after_metric_id",
        }
        if type(payload) is not dict or set(payload) != expected:
            raise ValueError("metric_search_cursor_invalid")
        if payload["version"] != "metric-search-page.v1":
            raise ValueError("metric_search_cursor_version_unsupported")
        if payload["catalog_revision"] != self._catalog_revision:
            raise ValueError("metric_search_cursor_catalog_changed")
        if payload["query_sha256"] != query_digest:
            raise ValueError("metric_search_cursor_query_changed")
        if payload["page_size"] != page_size:
            raise ValueError("metric_search_cursor_page_size_changed")
        if type(payload["offset"]) is not int or payload["offset"] < 1:
            raise ValueError("metric_search_cursor_invalid")
        if type(payload["after_confidence"]) not in {int, float} or not math.isfinite(
            payload["after_confidence"]
        ):
            raise ValueError("metric_search_cursor_invalid")
        if not isinstance(payload["after_metric_id"], str) or not payload["after_metric_id"]:
            raise ValueError("metric_search_cursor_invalid")
        return payload

    def _iter_exact_alias(self, query_lower: str) -> Iterator[SearchResult]:
        """Yield every contract that owns the exact normalized alias."""

        for metric_id in self._alias_index.get(query_lower, ()):
            contract = self._contracts[metric_id]
            yield SearchResult(
                binding=MetricBinding.from_contract(contract),
                contract=contract,
                confidence=1.0,
                matched_alias=query_lower,
                route="lexical",
                explanations=(
                    f"Exact alias match for '{query_lower}'.",
                    "Semantic search skipped because deterministic lexical match succeeded.",
                ),
                score_breakdown={"lexical": 1.0, "semantic": 0.0},
            )

    def _search_exact_alias(self, query_lower: str) -> list[SearchResult]:
        """Return exact aliases in deterministic result order."""

        return sorted(self._iter_exact_alias(query_lower), key=self._rank_key)

    def _fuzzy_result_for_contract(
        self,
        query_lower: str,
        contract: DataContract,
    ) -> SearchResult | None:
        aliases = {
            value.lower().strip()
            for value in (
                contract.metric_id,
                contract.display_name,
                *contract.aliases,
                contract.metric_id.split(".")[-1],
                *contract.tags,
            )
        }
        best_similarity = 0.0
        best_alias = ""
        for alias in aliases:
            if not alias:
                continue
            similarity = self._compute_similarity(query_lower, alias)
            if similarity > best_similarity or (
                similarity == best_similarity and similarity > 0.3 and alias < best_alias
            ):
                best_similarity = similarity
                best_alias = alias
        if best_similarity <= 0.3:
            return None
        return SearchResult(
            binding=MetricBinding.from_contract(contract),
            contract=contract,
            confidence=best_similarity,
            matched_alias=best_alias,
            route="lexical",
            explanations=(
                f"Lexical fallback matched alias '{best_alias}' with "
                f"similarity {best_similarity:.2f}.",
            ),
            score_breakdown={"lexical": best_similarity, "semantic": 0.0},
        )

    def _iter_fuzzy(self, query_lower: str) -> Iterator[SearchResult]:
        """Yield one best fuzzy match per metric without a catalog-sized map."""

        for contract in self._contracts.values():
            result = self._fuzzy_result_for_contract(query_lower, contract)
            if result is not None:
                yield result

    def _search_fuzzy(self, query_lower: str) -> list[SearchResult]:
        return sorted(self._iter_fuzzy(query_lower), key=self._rank_key)

    def _iter_semantic_results(self, query_lower: str) -> Iterator[SearchResult]:
        """Yield semantically ranked results with only local lexical enrichment."""

        for match in self._semantic_index.iter_search(query_lower, min_score=0.28):
            contract = self._contracts.get(match.metric_id)
            if contract is None:
                continue
            lexical = self._fuzzy_result_for_contract(query_lower, contract)
            yield self._build_semantic_result(query_lower, match, lexical)

    def _iter_route(self, query_lower: str, route: str) -> Iterator[SearchResult]:
        if route == "exact":
            yield from self._iter_exact_alias(query_lower)
        elif route == "semantic":
            yield from self._iter_semantic_results(query_lower)
        else:
            yield from self._iter_fuzzy(query_lower)

    def _build_semantic_result(
        self,
        query_lower: str,
        match: SemanticSearchMatch,
        lexical: SearchResult | None,
    ) -> SearchResult:
        """Build one explainable semantic result using its own lexical aliases."""

        contract = self._contracts[match.metric_id]
        query_terms = set(self._tokenize(query_lower))
        lexical_score = lexical.confidence if lexical is not None else 0.0
        coverage = len(set(match.supporting_tokens)) / max(1, len(query_terms))
        combined_score = min(1.0, match.score * 0.70 + coverage * 0.25 + lexical_score * 0.05)
        explanations = [
            f"Semantic rank {match.score:.2f} from enriched catalog metadata.",
            f"Query coverage {coverage:.2f}.",
        ]
        if match.supporting_tokens:
            explanations.append("Supporting tokens: " + ", ".join(match.supporting_tokens))
        if lexical is not None and lexical.matched_alias:
            explanations.append(f"Lexical hint preserved from alias '{lexical.matched_alias}'.")
        vector_metadata: dict[str, object] = {
            "source": match.vector_metadata.source,
            "schema_version": match.vector_metadata.schema_version,
            "embedding_model": match.vector_metadata.embedding_model,
            "timestamp": match.vector_metadata.timestamp,
            "invalidation_policy": match.vector_metadata.invalidation_policy,
            "fingerprint": match.vector_metadata.fingerprint,
        }
        return SearchResult(
            binding=MetricBinding.from_contract(contract),
            contract=contract,
            confidence=combined_score,
            matched_alias=lexical.matched_alias if lexical is not None else None,
            route="semantic",
            explanations=tuple(explanations),
            score_breakdown={
                "semantic": match.score,
                "coverage": coverage,
                "lexical": lexical_score,
            },
            vector_metadata=vector_metadata,
        )

    def _build_semantic_results(
        self,
        query_lower: str,
        semantic_matches: list[SemanticSearchMatch],
        lexical_matches: Sequence[SearchResult],
    ) -> list[SearchResult]:
        lexical_by_metric = {item.contract.metric_id: item for item in lexical_matches}
        query_terms = set(self._tokenize(query_lower))
        results: list[SearchResult] = []
        for match in semantic_matches:
            contract = self._contracts.get(match.metric_id)
            if contract is None:
                continue
            lexical = lexical_by_metric.get(match.metric_id)
            lexical_score = lexical.confidence if lexical is not None else 0.0
            coverage = len(set(match.supporting_tokens)) / max(1, len(query_terms))
            combined_score = min(1.0, match.score * 0.70 + coverage * 0.25 + lexical_score * 0.05)
            explanations = [
                f"Semantic rank {match.score:.2f} from enriched catalog metadata.",
                f"Query coverage {coverage:.2f}.",
            ]
            if match.supporting_tokens:
                explanations.append("Supporting tokens: " + ", ".join(match.supporting_tokens))
            if lexical is not None and lexical.matched_alias:
                explanations.append(f"Lexical hint preserved from alias '{lexical.matched_alias}'.")
            vector_metadata: dict[str, object] = {
                "source": match.vector_metadata.source,
                "schema_version": match.vector_metadata.schema_version,
                "embedding_model": match.vector_metadata.embedding_model,
                "timestamp": match.vector_metadata.timestamp,
                "invalidation_policy": match.vector_metadata.invalidation_policy,
                "fingerprint": match.vector_metadata.fingerprint,
            }
            results.append(
                SearchResult(
                    binding=MetricBinding.from_contract(contract),
                    contract=contract,
                    confidence=combined_score,
                    matched_alias=lexical.matched_alias if lexical is not None else None,
                    route="semantic",
                    explanations=tuple(explanations),
                    score_breakdown={
                        "semantic": match.score,
                        "coverage": coverage,
                        "lexical": lexical_score,
                    },
                    vector_metadata=vector_metadata,
                )
            )
        return results

    def _needs_disambiguation(self, results: list[SearchResult]) -> bool:
        """
        Determine if disambiguation is required.

        Returns True if:
        - No results found
        - Best result confidence < threshold
        - Multiple results with similar confidence (ambiguous)
        """

        if not results:
            return True

        best = results[0]
        if best.confidence < self._threshold:
            return True

        if len(results) >= 2:
            second = results[1]
            if (best.confidence - second.confidence) < 0.2 and second.confidence > 0.5:
                return True

        return False

    def _compute_similarity(self, query: str, candidate: str) -> float:
        """
        Compute lexical similarity between query and candidate.

        Uses Jaccard similarity on word tokens with simple prefix/substring boosts.
        """

        query_tokens = set(self._tokenize(query))
        candidate_tokens = set(self._tokenize(candidate))

        if not query_tokens or not candidate_tokens:
            return 0.0

        intersection = len(query_tokens & candidate_tokens)
        union = len(query_tokens | candidate_tokens)

        jaccard = intersection / union if union > 0 else 0.0

        substring_boost = 0.0
        if query in candidate or candidate in query:
            substring_boost = 0.3

        prefix_boost = 0.0
        if candidate.startswith(query) or query.startswith(candidate):
            prefix_boost = 0.2

        return min(1.0, jaccard + substring_boost + prefix_boost)

    def _tokenize(self, text: str) -> list[str]:
        """Tokenize text into normalized words."""

        normalized = text.replace("_", " ").replace(".", " ").replace("-", " ")
        return [token for token in normalized.split() if token]

    def resolve(self, query: str) -> MetricBinding:
        """
        Resolve a query to a single binding.

        Convenience method that raises if disambiguation is needed.
        """

        response = self.search(query)

        if response.search_reach != "complete":
            raise ValueError(
                f"Cannot resolve '{query}': search reach is {response.search_reach} "
                "within the provided metric catalog."
            )

        if response.needs_disambiguation:
            if not response.results:
                raise ValueError(
                    f"No metrics found matching '{query}' in the provided metric catalog. "
                    f"Available metrics: {list(self._contracts.keys())[:5]}..."
                )
            options = [
                f"  - {r.contract.display_name} ({r.contract.metric_id}): {r.confidence:.0%}"
                for r in response.results
            ]
            raise ValueError(
                f"Ambiguous query '{query}'. Please specify one of:\n" + "\n".join(options)
            )

        if response.best_match is None:
            raise ValueError(f"No best match available for '{query}'.")
        return response.best_match.binding
