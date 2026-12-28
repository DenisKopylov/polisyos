from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import NamedTuple

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ArtifactRef, load_core_json_artifact
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import content_hash
from polisyos.fabric import EntityRecord
from polisyos.scholar.search import ScopedSearchRequest
from polisyos.scholar.search.cache import UrlFetchCache
from polisyos.scholar.search.fetcher import (
    _extract_title_and_text,
    fetch_open_page,
    local_source_key_from_url_and_content,
)
from polisyos.scholar.search.models import (
    FetchResult,
    QueryGraph,
    ResearchBrief,
    SearchBudgetControls,
    SearchConstraints,
    SourceMetadata,
    SourceSnippet,
    WebEvidenceBundle,
    WebSearchHit,
)
from polisyos.scholar.search.providers import ProviderFailoverPolicy
from polisyos.scholar.search.scoped import ScopedCitation
from polisyos.scholar.search.scoring import build_source_metadata
from polisyos.scholar.search.security import sanitize_untrusted_text
from polisyos.scholar.search.service import ScholarDeepSearchService

_NAMES = (
    ("ru", "Министерство социальной политики Украины"),
    ("uk", "Міністерство соціальної політики України"),
    ("en", "Ministry of Social Policy of Ukraine"),
    ("ro", "Ministerul Politicii Sociale al Ucrainei"),
)
_OWNER_SOURCE = "ua.ministry_name_registry"
_OWNER_NAMESPACE = "ua.public_ministries"
_OWNER_ENTITY_ID = "UA-MSP"
_POPULATION_SCOPE = "ukraine_residents"
_AS_OF = date(2024, 6, 1)
_ORIGINAL_QUESTION = "Хто відповідає за соціальну політику в Україні?"


def test_scoped_search_routes_reuse_the_request_and_source_models() -> None:
    from polisyos.fabric.entity_resolution.models import EntityRecord as SourceRecord
    from polisyos.scholar.search.scoped import ScopedSearchRequest as OwnerRequest
    from polisyos.scientist.agent.workers import WorkerSourcePolicy

    assert EntityRecord is SourceRecord
    assert ScopedSearchRequest is OwnerRequest
    assert WorkerSourcePolicy.model_fields["scoped_query"].annotation == OwnerRequest | None


class _RaisingProvider:
    name = "raising"

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def search(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float,
    ) -> list[WebSearchHit]:
        del constraints, max_results, timeout_s
        self.calls.append(query)
        raise AssertionError("scoped lookup must not call a public web provider")


class ScopedSearchFixture(NamedTuple):
    cas: FileSystemCAS
    service: ScholarDeepSearchService
    corpus: WebEvidenceBundle
    corpus_ref: ArtifactRef
    request: ScopedSearchRequest
    source: SourceMetadata
    owner_names: tuple[EntityRecord, ...]
    wrong_group: EntityRecord
    expected_snippet_ids: tuple[str, ...]
    wrong_group_snippet_id: str
    original_question: str
    provider: _RaisingProvider


def _cache_html_page(
    cas: FileSystemCAS,
    *,
    url: str,
    html: str,
) -> tuple[bytes, str, FetchResult]:
    raw_bytes = html.encode("utf-8")
    title, extracted = _extract_title_and_text(raw_bytes, mime="text/html", final_url=url)
    extracted = sanitize_untrusted_text(extracted)
    digest = content_hash(raw_bytes)
    fetched = FetchResult(
        url=url,
        final_url=url,
        title=title,
        text=extracted,
        content_type="text/html",
        content_sha256=digest,
        byte_size=len(raw_bytes),
        status="ok",
        source_type="government",
    )
    cached = UrlFetchCache(cas=cas).put(fetched, raw_bytes=raw_bytes).to_fetch_result()
    return raw_bytes, extracted, cached


def build_scoped_search_fixture(tmp_path: Path) -> ScopedSearchFixture:
    """Create a selected 1.1 Scholar corpus with raw-page-backed local name spans."""
    cas = FileSystemCAS(tmp_path / "cas")
    provider = _RaisingProvider()
    service = ScholarDeepSearchService(
        cas=cas,
        provider_policy=ProviderFailoverPolicy([provider]),
    )
    names = dict(_NAMES)
    page_html = (
        "<html><head><title>Public entity register</title></head><body>"
        f"<p>Historical Russian name: {names['ru']}</p>"
        f"<p>Current Ukrainian name: {names['uk']}</p>"
        f"<p>English name: {names['en']}</p>"
        f"<p>Local Romanian name: {names['ro']}</p>"
        f"<p>A separate entity uses the same Ukrainian label: {names['uk']}</p>"
        "</body></html>"
    )
    url = "https://registry.gov.ua/public-entities/ministry"
    raw_bytes, extracted, fetched = _cache_html_page(cas, url=url, html=page_html)
    source_id = local_source_key_from_url_and_content(url, content_hash(raw_bytes))
    hit = WebSearchHit(
        url=url,
        provider="fixture",
        query="public entity name register",
        rank=1,
        source_type="government",
    )
    source = build_source_metadata(source_id=source_id, hit=hit, fetch=fetched)
    assert source.raw_artifact_ref is not None
    assert source.raw_artifact_ref.manifest_profile_sha256 is not None
    assert source.byte_size == len(raw_bytes)

    snippet_specs = [
        ("snip.scope.ru", names["ru"]),
        ("snip.scope.uk", names["uk"]),
        ("snip.scope.en", names["en"]),
        ("snip.scope.ro", names["ro"]),
        ("snip.scope.uk.other", names["uk"]),
    ]
    snippets: list[SourceSnippet] = []
    offset = 0
    for (snippet_id, phrase), (name_locale, _name) in zip(
        snippet_specs,
        (*_NAMES, _NAMES[1]),
        strict=True,
    ):
        start = extracted.index(phrase, offset)
        end = start + len(phrase)
        snippets.append(
            SourceSnippet(
                snippet_id=snippet_id,
                source_id=source_id,
                url=url,
                query_node_id="corpus.root",
                perspective=f"source_name:{name_locale}",
                text=extracted[start:end],
                start_char=start,
                end_char=end,
                relevance_score=1.0,
            )
        )
        offset = end

    brief = ResearchBrief(question=_ORIGINAL_QUESTION, locale="uk")
    corpus = WebEvidenceBundle(
        schema_version="1.1",
        bundle_id="bundle.scoped-name-corpus",
        brief=brief,
        query_graph=QueryGraph(brief=brief),
        sources=[source],
        snippets=snippets,
    )
    corpus_ref = service.persist_bundle(corpus)
    assert corpus_ref.manifest_profile_sha256 is not None

    owner_names = tuple(
        EntityRecord(
            entity_id=_OWNER_ENTITY_ID,
            canonical_name=name,
            source=_OWNER_SOURCE,
            namespace=_OWNER_NAMESPACE,
            provenance_ref=f"{source.raw_artifact_ref.artifact_id}#{snippet_id}",
            name_locale=locale,
            territory="UA",
            valid_from=date(2010, 1, 1),
            valid_until=date(2030, 12, 31),
        )
        for (locale, name), (snippet_id, _phrase) in zip(
            _NAMES,
            snippet_specs[:4],
            strict=True,
        )
    )
    citations = [
        ScopedCitation(
            source_id=source_id,
            snippet_id=snippet.snippet_id,
            entity=owner_name,
            population_scope=_POPULATION_SCOPE,
            negated=False,
            quote_locale=locale,
        )
        for (locale, _name), owner_name, snippet in zip(
            _NAMES,
            owner_names,
            snippets[:4],
            strict=True,
        )
    ]
    wrong_group_snippet = snippets[4]
    wrong_group = EntityRecord(
        entity_id="UA-MSP-CHILD",
        canonical_name=names["uk"],
        source=_OWNER_SOURCE,
        namespace="ua.related_public_entities",
        provenance_ref=f"{source.raw_artifact_ref.artifact_id}#{wrong_group_snippet.snippet_id}",
        name_locale="uk",
        territory="UA",
        valid_from=date(2010, 1, 1),
        valid_until=date(2030, 12, 31),
    )
    citations.append(
        ScopedCitation(
            source_id=source_id,
            snippet_id=wrong_group_snippet.snippet_id,
            entity=wrong_group,
            population_scope=_POPULATION_SCOPE,
            negated=False,
            quote_locale="uk",
        )
    )
    request = ScopedSearchRequest(
        original_question=_ORIGINAL_QUESTION,
        gap="identify the source-owned name for the responsible ministry",
        source=_OWNER_SOURCE,
        namespace=_OWNER_NAMESPACE,
        entity_id=_OWNER_ENTITY_ID,
        jurisdiction="UA",
        population_scope=_POPULATION_SCOPE,
        negated=False,
        as_of=_AS_OF,
        owner_names=owner_names,
        corpus_ref=corpus_ref,
        citations=tuple(citations),
    )
    return ScopedSearchFixture(
        cas=cas,
        service=service,
        corpus=corpus,
        corpus_ref=corpus_ref,
        request=request,
        source=source,
        owner_names=owner_names,
        wrong_group=wrong_group,
        expected_snippet_ids=tuple(snippet.snippet_id for snippet in snippets[:4]),
        wrong_group_snippet_id=wrong_group_snippet.snippet_id,
        original_question=_ORIGINAL_QUESTION,
        provider=provider,
    )


def _assert_unsupported_candidate_only(
    result: WebEvidenceBundle,
    *,
    claim_id: str,
) -> dict[str, object]:
    assert len(result.claim_supports) == 1
    support = result.claim_supports[0]
    assert support.claim_id == claim_id
    assert support.source_ids == []
    assert support.snippet_ids == []
    assert support.support_score == 0
    assert support.conflict_score == 0
    assert support.metadata["support_status"] == "unsupported"
    discovery = support.metadata["scoped_discovery"]
    assert discovery["authority_purpose"] == "candidate_discovery"
    assert discovery["rule_version"] == "scholar.scoped_search.v1"
    assert {"gap", "candidates", "excluded"} <= set(discovery)
    return discovery


def _assert_query_traces_cover_executed_variants(result: WebEvidenceBundle) -> None:
    nodes = {node.node_id: node.query for node in result.query_graph.nodes}
    traces = {trace.query_node_id: trace.query for trace in result.query_traces}
    assert len(traces) == len(result.query_traces)
    assert traces == nodes


def test_scoped_input_collections_scale_with_configured_budgets(tmp_path: Path) -> None:
    fixture = build_scoped_search_fixture(tmp_path)
    owners = [*fixture.owner_names]
    for index in range(66):
        owners.append(
            fixture.owner_names[0].model_copy(
                update={
                    "canonical_name": f"Expanded ministry name {index}",
                    "provenance_ref": f"{fixture.owner_names[0].provenance_ref}#{index}",
                }
            )
        )
    citations = [
        fixture.request.citations[0].model_copy(
            update={"source_id": f"source-{index}", "snippet_id": f"snippet-{index}"}
        )
        for index in range(129)
    ]
    request_payload = fixture.request.model_dump(mode="python")
    request_payload["owner_names"] = owners
    request_payload["citations"] = citations

    request = ScopedSearchRequest.model_validate(request_payload)
    budget = SearchBudgetControls(
        max_search_queries=100,
        max_search_pages=200,
        search_page_size=100,
        max_scoped_owner_names=100,
        max_scoped_citations=200,
    )

    assert len(request.owner_names) == 70
    assert len(request.citations) == 129
    assert len(tuple(request.iter_variants())) == 70
    assert budget.max_scoped_owner_names == 100
    assert budget.max_scoped_citations == 200


@pytest.mark.asyncio
async def test_scoped_deep_search_replays_exact_names_without_promoting_claim_support(
    tmp_path: Path,
) -> None:
    fixture = build_scoped_search_fixture(tmp_path)
    request = fixture.request
    service = fixture.service
    result = await service.deep_search(
        question=request.original_question,
        constraints=SearchConstraints(locale="uk", scoped_query=request),
    )
    discovery = _assert_unsupported_candidate_only(result, claim_id=request.claim_id)

    assert result.schema_version == "1.2"
    assert result.brief.scoped_query == request
    assert result.query_graph.brief.scoped_query == request
    assert result.query_graph.brief == result.brief
    assert all(node.query_mode == "literal" for node in result.query_graph.nodes)
    assert all(node.replay_context is not None for node in result.query_graph.nodes)
    assert all(trace.replay_context is not None for trace in result.query_traces)
    assert all(
        context.claim_id == request.claim_id
        and context.population_scope == request.population_scope
        and context.support_gap == request.gap
        for node in result.query_graph.nodes
        for context in node.claim_contexts
    )
    _assert_query_traces_cover_executed_variants(result)
    expected_queries = {record.canonical_name for record in fixture.owner_names}
    assert {node.query for node in result.query_graph.nodes} == expected_queries
    assert {trace.query for trace in result.query_traces} == expected_queries

    candidates = discovery["candidates"]
    excluded = discovery["excluded"]
    assert len(candidates) == 4
    assert {row["scope_id"] for row in candidates} == {fixture.owner_names[0].scope_id}
    assert {row["quote_locale"] for row in candidates} == {locale for locale, _name in _NAMES}
    assert {(row["query"], row["locale"], row["snippet_id"]) for row in candidates} == {
        (record.canonical_name, locale, snippet_id)
        for (locale, _name), record, snippet_id in zip(
            _NAMES,
            fixture.owner_names,
            fixture.expected_snippet_ids,
            strict=True,
        )
    }
    assert all(not row["reasons"] for row in candidates)
    assert all(
        {
            "source_id",
            "snippet_id",
            "quote_locale",
            "query",
            "locale",
            "reasons",
            "scope_id",
        }
        <= set(row)
        for row in (*candidates, *excluded)
    )

    wrong_group_rows = [
        row for row in excluded if row["snippet_id"] == fixture.wrong_group_snippet_id
    ]
    assert len(wrong_group_rows) == 1
    assert wrong_group_rows[0]["scope_id"] == fixture.wrong_group.scope_id
    assert {"entity_id_mismatch", "namespace_mismatch"} <= set(wrong_group_rows[0]["reasons"])
    assert fixture.wrong_group.scope_id not in {row["scope_id"] for row in candidates}

    assert {source.source_id for source in result.sources} == {fixture.source.source_id}
    assert {snippet.snippet_id for snippet in result.snippets} == set(fixture.expected_snippet_ids)
    assert fixture.wrong_group_snippet_id not in {snippet.snippet_id for snippet in result.snippets}
    assert fixture.provider.calls == []

    result_ref = service.persist_bundle(result)
    assert result_ref.manifest_profile_sha256 is not None
    payload = load_core_json_artifact(fixture.cas, result_ref)
    persisted = WebEvidenceBundle.model_validate(payload)
    assert persisted == result
    assert persisted.claim_supports[0].metadata["scoped_discovery"] == discovery
    assert service.persist_bundle(persisted).artifact_id == result_ref.artifact_id

    forged_scoped = persisted.model_dump(mode="python", exclude_none=True)
    forged_scoped["claim_supports"][0]["metadata"]["support_status"] = "supported"
    with pytest.raises(ValidationError, match="scoped discovery cannot establish claim support"):
        WebEvidenceBundle.model_validate(forged_scoped)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changed_field", "changed_value", "expected_reason"),
    [
        ("jurisdiction", "PL", "no_applicable_owner_name"),
        ("population_scope", "regional_residents", "population_scope_mismatch"),
        ("negated", True, "polarity_mismatch"),
        ("as_of", date(2035, 1, 1), "no_applicable_owner_name"),
        ("namespace", "ua.other_ministries", "no_applicable_owner_name"),
    ],
)
async def test_scoped_search_keeps_single_scope_changes_out_of_candidates(
    tmp_path: Path,
    changed_field: str,
    changed_value: object,
    expected_reason: str,
) -> None:
    fixture = build_scoped_search_fixture(tmp_path)
    baseline = await fixture.service.deep_search(
        question=fixture.original_question,
        constraints=SearchConstraints(locale="uk", scoped_query=fixture.request),
    )
    assert len(baseline.snippets) == 4
    request = fixture.request.model_copy(update={changed_field: changed_value})
    result = await fixture.service.deep_search(
        question=fixture.original_question,
        constraints=SearchConstraints(locale="uk", scoped_query=request),
    )
    discovery = _assert_unsupported_candidate_only(result, claim_id=request.claim_id)

    assert result.brief.question == fixture.original_question
    assert result.brief.scoped_query == request
    assert discovery["candidates"] == []
    assert discovery["excluded"]
    assert all(expected_reason in row["reasons"] for row in discovery["excluded"])
    assert result.sources == []
    assert result.snippets == []
    _assert_query_traces_cover_executed_variants(result)
    assert fixture.provider.calls == []


@pytest.mark.asyncio
async def test_scoped_search_requires_an_exact_whole_name_without_lexical_reassignment(
    tmp_path: Path,
) -> None:
    fixture = build_scoped_search_fixture(tmp_path)
    nonmatching_name = fixture.owner_names[2].model_copy(
        update={"canonical_name": "Ministry of Social Policy of Ukraine Agency"}
    )
    request = fixture.request.model_copy(update={"owner_names": (nonmatching_name,)})
    result = await fixture.service.deep_search(
        question=fixture.original_question,
        constraints=SearchConstraints(locale="uk", scoped_query=request),
    )
    discovery = _assert_unsupported_candidate_only(result, claim_id=request.claim_id)

    assert discovery["candidates"] == []
    assert discovery["excluded"]
    assert all("name_not_in_quote" in row["reasons"] for row in discovery["excluded"])
    assert result.sources == []
    assert result.snippets == []
    _assert_query_traces_cover_executed_variants(result)
    assert fixture.provider.calls == []


@pytest.mark.asyncio
async def test_scoped_search_fails_closed_when_corpus_cas_or_manifest_is_missing(
    tmp_path: Path,
) -> None:
    fixture = build_scoped_search_fixture(tmp_path)
    empty_cas = FileSystemCAS(tmp_path / "empty-cas")
    empty_service = ScholarDeepSearchService(
        cas=empty_cas,
        provider_policy=ProviderFailoverPolicy([_RaisingProvider()]),
    )

    with pytest.raises(ValueError, match="scoped search"):
        await empty_service.deep_search(
            question=fixture.original_question,
            constraints=SearchConstraints(locale="uk", scoped_query=fixture.request),
        )


@pytest.mark.asyncio
async def test_scoped_search_rejects_tampered_or_wrong_kind_corpus_refs(
    tmp_path: Path,
) -> None:
    fixture = build_scoped_search_fixture(tmp_path)
    assert fixture.source.raw_artifact_ref is not None
    invalid_refs = (
        fixture.corpus_ref.model_copy(update={"manifest_profile_sha256": None}),
        fixture.corpus_ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "0" * 64}),
        fixture.source.raw_artifact_ref,
    )
    for invalid_ref in invalid_refs:
        request = fixture.request.model_copy(update={"corpus_ref": invalid_ref})
        with pytest.raises(ValueError, match="scoped search"):
            await fixture.service.deep_search(
                question=fixture.original_question,
                constraints=SearchConstraints(locale="uk", scoped_query=request),
            )
    assert fixture.provider.calls == []


@pytest.mark.asyncio
async def test_scoped_search_rejects_a_source_whose_raw_cas_content_does_not_match(
    tmp_path: Path,
) -> None:
    fixture = build_scoped_search_fixture(tmp_path)
    alternate_raw, _alternate_text, alternate_fetch = _cache_html_page(
        fixture.cas,
        url="https://registry.gov.ua/public-entities/alternate",
        html="<html><body><p>Different source bytes.</p></body></html>",
    )
    assert alternate_fetch.raw_artifact_ref is not None
    changed_source = fixture.source.model_copy(
        update={
            "raw_artifact_ref": alternate_fetch.raw_artifact_ref,
            "artifact_id": str(alternate_fetch.raw_artifact_ref.artifact_id),
            "byte_size": len(alternate_raw),
        }
    )
    changed_corpus = fixture.corpus.model_copy(update={"sources": [changed_source]})
    changed_corpus_ref = fixture.service.persist_bundle(changed_corpus)
    request = fixture.request.model_copy(update={"corpus_ref": changed_corpus_ref})

    with pytest.raises(ValueError, match="scoped search"):
        await fixture.service.deep_search(
            question=fixture.original_question,
            constraints=SearchConstraints(locale="uk", scoped_query=request),
        )
    assert fixture.provider.calls == []


@pytest.mark.asyncio
async def test_scoped_search_keeps_a_namesake_for_another_population_separate(
    tmp_path: Path,
) -> None:
    """Only the audience of the second identical quotation differs."""
    fixture = build_scoped_search_fixture(tmp_path)
    seed = fixture.request
    other = seed.citations[-1].model_copy(
        update={
            "entity": seed.citations[1].entity,
            "population_scope": "regional_residents",
        }
    )
    request = seed.model_copy(update={"citations": (seed.citations[1], other)})
    result = await fixture.service.deep_search(
        question=request.original_question,
        constraints=SearchConstraints(locale="uk", scoped_query=request),
    )
    discovery = _assert_unsupported_candidate_only(result, claim_id=request.claim_id)
    (accepted,) = discovery["candidates"]
    (rejected,) = discovery["excluded"]
    assert accepted["scope_id"] == rejected["scope_id"]
    assert accepted["query"] == rejected["query"]
    assert rejected["reasons"] == ["population_scope_mismatch"]
    assert [snippet.snippet_id for snippet in result.snippets] == [accepted["snippet_id"]]
    assert rejected["snippet_id"] == other.snippet_id
    assert not fixture.provider.calls


@pytest.mark.asyncio
async def test_scoped_search_cannot_reach_a_web_adapter_or_the_url_cache(tmp_path: Path) -> None:
    fixture = build_scoped_search_fixture(tmp_path)
    constraints = SearchConstraints(locale="uk", scoped_query=fixture.request)
    with pytest.raises(ValueError, match="scoped search is local only"):
        await ProviderFailoverPolicy([fixture.provider]).search(
            fixture.request.original_question,
            constraints=constraints,
            max_results=1,
        )
    assert fixture.provider.calls == []
    with pytest.raises(ValueError, match="scoped search is local only"):
        await fetch_open_page("invalid-url", constraints=constraints)
