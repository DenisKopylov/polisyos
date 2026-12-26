from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactRef
from polisyos.core.artifacts.manifest import ProducerInfo, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec, content_hash
from polisyos.fabric.entity_resolution import EntityRecord
from polisyos.scholar.search.cache import UrlFetchCache
from polisyos.scholar.search.fetcher import (
    _extract_title_and_text,
    local_source_key_from_url_and_content,
)
from polisyos.scholar.search.jobs import DeepResearchJobManager
from polisyos.scholar.search.models import (
    ClaimSupportLink,
    FetchResult,
    FetchSafetyEvent,
    QueryGraph,
    QueryNode,
    ResearchBrief,
    SearchBudgetControls,
    SearchConstraints,
    SourceMetadata,
    SourceRelationship,
    SourceSnippet,
    WebEvidenceBundle,
    WebSearchHit,
)
from polisyos.scholar.search.scoped import ScopedCitation, ScopedSearchRequest
from polisyos.scholar.search.scoring import build_source_metadata, compress_page_to_snippets
from polisyos.scholar.search.security import sanitize_untrusted_text
from polisyos.scholar.search.service import ScholarDeepSearchService, _build_claim_supports
from polisyos.scholar.search.source_binding import validate_web_evidence_source_binding
from polisyos.scientist.evidence.verifier import verify_web_evidence_bundle
from polisyos.scientist.methods.research_dag.models import ResearchEdgeType
from polisyos.scientist.methods.research_dag.projections import (
    project_web_evidence_bundle_to_research_dag,
)


def _bundle_for_source(
    cas: FileSystemCAS,
    *,
    text: str = "Minimum wage increased earnings for low-wage workers.",
) -> WebEvidenceBundle:
    url = "https://agency.gov/minimum-wage"
    raw_bytes = f"<html><body><p>{text}</p></body></html>".encode()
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
    fetched = UrlFetchCache(cas=cas).put(fetched, raw_bytes=raw_bytes).to_fetch_result()
    source_id = local_source_key_from_url_and_content(url, digest)
    hit = WebSearchHit(
        url=url,
        provider="fixture",
        query="minimum wage earnings",
        rank=1,
        source_type="government",
    )
    source = build_source_metadata(source_id=source_id, hit=hit, fetch=fetched)
    snippets = compress_page_to_snippets(
        source_id=source_id,
        url=url,
        text=extracted,
        query_node_id="q1",
        perspective="overview",
        query_terms=["earnings"],
        max_snippets=1,
        window_chars=len(extracted),
    )
    assert len(snippets) == 1
    brief = ResearchBrief(question="minimum wage earnings")
    return WebEvidenceBundle(
        bundle_id="bundle.source-binding",
        brief=brief,
        query_graph=QueryGraph(brief=brief),
        sources=[source],
        snippets=snippets,
    )


def test_source_binding_replays_real_cache_artifact_and_snippet_extraction(
    tmp_path: Path,
) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    bundle = _bundle_for_source(cas)

    result = validate_web_evidence_source_binding(bundle, cas=cas)

    assert result.passed is True
    assert result.violations == ()
    assert result.source_text_by_id[bundle.sources[0].source_id].startswith("Minimum wage")
    assert bundle.sources[0].raw_artifact_ref is not None
    assert bundle.sources[0].artifact_id == str(bundle.sources[0].raw_artifact_ref.artifact_id)
    assert verify_web_evidence_bundle(bundle, cas=cas).passed is True


def test_source_binding_rejects_plausible_but_invented_snippet_and_shifted_span(
    tmp_path: Path,
) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    bundle = _bundle_for_source(cas)
    snippet = bundle.snippets[0]

    invented = bundle.model_copy(
        update={"snippets": [snippet.model_copy(update={"text": "invented quote"})]}
    )
    shifted = bundle.model_copy(
        update={
            "snippets": [
                snippet.model_copy(
                    update={
                        "start_char": snippet.start_char + 1,
                    }
                )
            ]
        }
    )

    assert "span_text_mismatch:snip." in ";".join(
        validate_web_evidence_source_binding(invented, cas=cas).violations
    )
    assert "span_text_mismatch:snip." in ";".join(
        validate_web_evidence_source_binding(shifted, cas=cas).violations
    )
    assert verify_web_evidence_bundle(invented, cas=cas).passed is False


def test_source_binding_covers_every_snippet_in_the_bundle(tmp_path: Path) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    bundle = _bundle_for_source(cas)
    source_text = validate_web_evidence_source_binding(bundle, cas=cas).source_text_by_id[
        bundle.sources[0].source_id
    ]
    second_text = source_text[:12]
    second_snippet = bundle.snippets[0].model_copy(
        update={
            "snippet_id": "snip.second",
            "text": second_text,
            "start_char": 0,
            "end_char": len(second_text),
        }
    )
    two_snippets = bundle.model_copy(update={"snippets": [bundle.snippets[0], second_snippet]})
    second_invented = second_snippet.model_copy(update={"text": "invented text"})
    tampered = two_snippets.model_copy(update={"snippets": [bundle.snippets[0], second_invented]})

    assert validate_web_evidence_source_binding(two_snippets, cas=cas).passed is True
    result = validate_web_evidence_source_binding(tampered, cas=cas)
    assert result.passed is False
    assert "span_text_mismatch:snip.second" in result.violations


def test_source_binding_fails_closed_without_resolvable_raw_snapshot(tmp_path: Path) -> None:
    source_cas = FileSystemCAS(tmp_path / "source-cas")
    bundle = _bundle_for_source(source_cas)

    without_cas = validate_web_evidence_source_binding(bundle, cas=None)
    unavailable = validate_web_evidence_source_binding(
        bundle,
        cas=FileSystemCAS(tmp_path / "empty-cas"),
    )

    assert without_cas.passed is False
    assert any("source_cas_unavailable" in item for item in without_cas.violations)
    assert unavailable.passed is False
    assert any("source_artifact_unavailable" in item for item in unavailable.violations)


def test_source_binding_rejects_raw_artifact_with_wrong_manifest_contract(
    tmp_path: Path,
) -> None:
    from polisyos.core.artifacts.manifest import ProducerInfo, SchemaInfo
    from polisyos.core.artifacts.write_contract import ArtifactWriteOptions

    cas = FileSystemCAS(tmp_path / "cas")
    raw_bytes = b"<html><body>Minimum wage earnings</body></html>"
    ref = cas.put_bytes(
        raw_bytes,
        ArtifactWriteOptions(
            kind="unrelated.payload",
            media_type="text/html",
            schema=SchemaInfo(name="unrelated.payload", version="1.0"),
            producer=ProducerInfo(component="polisyos.scholar.search.cache", version="1.0.0"),
        ),
    )
    bundle = _bundle_for_source(cas)
    source = bundle.sources[0].model_copy(
        update={
            "artifact_id": str(ref.artifact_id),
            "raw_artifact_ref": ref,
            "content_sha256": content_hash(raw_bytes),
            "byte_size": len(raw_bytes),
        }
    )
    mismatched = bundle.model_copy(update={"sources": [source]})

    result = validate_web_evidence_source_binding(mismatched, cas=cas)

    assert result.passed is False
    assert any("source_manifest_contract_mismatch" in item for item in result.violations)


def test_source_binding_honors_selected_nondefault_manifest_view(tmp_path: Path) -> None:
    from polisyos.core.artifacts.manifest import ProducerInfo, SchemaInfo
    from polisyos.core.artifacts.write_contract import ArtifactWriteOptions

    cas = FileSystemCAS(tmp_path / "cas")
    bundle = _bundle_for_source(cas)
    source = bundle.sources[0]
    assert source.raw_artifact_ref is not None
    raw_bytes = cas.get_bytes(source.raw_artifact_ref)
    alternate_ref = cas.put_bytes(
        raw_bytes,
        ArtifactWriteOptions(
            kind="unrelated.payload",
            media_type="text/html",
            schema=SchemaInfo(name="unrelated.payload", version="1.0"),
            producer=ProducerInfo(component="polisyos.scholar.search.cache", version="1.0.0"),
        ),
    )
    assert alternate_ref.manifest_profile_sha256 is not None
    selected_alternate = bundle.model_copy(
        update={
            "sources": [
                source.model_copy(
                    update={
                        "raw_artifact_ref": alternate_ref,
                        "artifact_id": str(alternate_ref.artifact_id),
                    }
                )
            ]
        }
    )

    result = validate_web_evidence_source_binding(selected_alternate, cas=cas)

    assert result.passed is False
    assert any("source_manifest_contract_mismatch" in item for item in result.violations)


def test_source_binding_legacy_id_uses_only_the_default_manifest_view(
    tmp_path: Path,
) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    bundle = _bundle_for_source(cas)
    source = bundle.sources[0]
    legacy_source = source.model_copy(update={"raw_artifact_ref": None})
    legacy_bundle = bundle.model_copy(update={"sources": [legacy_source]})

    result = validate_web_evidence_source_binding(legacy_bundle, cas=cas)

    assert result.passed is True
    assert f"source_artifact_profileless_default:{source.source_id}" in result.warnings


def _persist_unchecked_scoped_bundle(
    cas: FileSystemCAS,
    bundle: WebEvidenceBundle,
) -> ArtifactRef:
    """Store a semantic-corruption fixture under the real Scholar manifest contract."""
    return cas.put_json(
        bundle.model_dump(mode="json", exclude_none=True),
        opts=ArtifactWriteOptions(
            kind="scholar.web_evidence_bundle",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.scholar.web_evidence_bundle", version=bundle.schema_version
            ),
            producer=ProducerInfo(component="polisyos.scholar.search.service", version="1.0.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _job_request(cas: FileSystemCAS, service: ScholarDeepSearchService) -> ScopedSearchRequest:
    corpus = _bundle_for_source(cas)
    ref = service.persist_bundle(corpus)
    assert ref.manifest_profile_sha256 is not None
    entity = EntityRecord(
        source="benefits",
        namespace="programs",
        entity_id="A-3",
        territory="UA",
        canonical_name="Minimum wage",
        name_locale="en",
        provenance_ref="source:terminology-3",
        valid_from=date(2023, 1, 1),
        valid_until=date(2026, 1, 1),
    )
    return ScopedSearchRequest(
        original_question="Що змінилося після перегляду ставки?",
        gap="Change in earnings among low-wage workers",
        source=entity.source,
        namespace="programs",
        entity_id=entity.entity_id,
        jurisdiction="UA",
        as_of=date(2025, 3, 1),
        population_scope="low-wage workers",
        negated=False,
        corpus_ref=ref,
        owner_names=(
            entity.model_copy(
                update={
                    "canonical_name": "Оплата праці",
                    "name_locale": "uk",
                }
            ),
            entity,
        ),
        citations=(
            ScopedCitation(
                source_id=corpus.sources[0].source_id,
                snippet_id=corpus.snippets[0].snippet_id,
                entity=entity,
                population_scope="low-wage workers",
                negated=False,
            ),
        ),
    )


@pytest.mark.asyncio
async def test_scoped_job_reopens_selected_corpus_without_inflating_claim_support(
    tmp_path: Path,
) -> None:
    """A later exact name drives discovery, never a positive verification edge."""
    cas = FileSystemCAS(tmp_path / "cas")
    service = ScholarDeepSearchService(cas=cas)
    request = _job_request(cas, service)
    constraints = SearchConstraints(scoped_query=request, locale="uk")
    manager = DeepResearchJobManager(service=service, cas=cas, status_root=tmp_path / "jobs")
    job = manager.submit(question=request.original_question, constraints=constraints)
    status = await manager.wait(job, deadline_s=10)
    assert status.status == "completed", status.error
    assert status.checkpoint_artifact_id
    result = status.result_bundle
    assert result and len(result.snippets) == 1
    row = result.claim_supports[0].metadata["scoped_discovery"]["candidates"][0]
    assert row["quote_locale"] is None and row["locale"] == "en"
    assert row["query"] == request.owner_names[1].canonical_name
    assert verify_web_evidence_bundle(result, cas=cas).passed
    verification = verify_web_evidence_bundle(result, cas=cas, require_claim_support=True)
    assert not verification.passed and "claim_support_required" in verification.violations
    assert verification.metadata["claim_support_count"] == 0
    dag = project_web_evidence_bundle_to_research_dag(result, run_id="scope-test")
    query = next(
        n
        for n in dag.nodes
        if n.metadata.get("query_node_id") == row["node_id"] and n.producer == "scholar.query_graph"
    )
    source = next(n for n in dag.nodes if n.producer == "scholar.fetch")
    assert [e.source_node_id for e in dag.edges if e.target_node_id == source.node_id] == [
        query.node_id
    ]
    assert not any(e.edge_type == ResearchEdgeType.SUPPORTS for e in dag.edges)
    assert dag.metadata["claim_support_count"] == 0
    assert any(n.metadata.get("authority_purpose") == "candidate_discovery" for n in dag.nodes)
    replay = manager.read_current_support(job)
    assert replay["status"] == "blocked"
    restored = await manager.resume(checkpoint_artifact_id=status.checkpoint_artifact_id)
    after = await manager.wait(restored, deadline_s=10)
    assert after.status == "completed", after.error
    assert after.result_bundle is not None and after.result_bundle.bundle_id == result.bundle_id

    spoof = result.model_copy(deep=True)
    spoof.claim_supports[0].metadata["scoped_discovery"]["candidates"][0]["query"] = "Other"
    with pytest.raises(ValueError, match="scoped search replay mismatch"):
        service.persist_bundle(spoof)
    with pytest.raises(ValueError, match="different query"):
        await service.deep_search(
            question=request.original_question,
            resume_bundle=result,
            constraints=SearchConstraints(
                locale="uk", scoped_query=request.model_copy(update={"negated": True})
            ),
        )
    blocked = await service.deep_search(
        question=request.original_question,
        constraints=constraints.model_copy(update={"blocked_domains": ["agency.gov"]}),
    )
    assert not blocked.snippets and not blocked.sources
    assert not verify_web_evidence_bundle(blocked, cas=cas, require_claim_support=True).passed
    assert (
        "blocked_domain"
        in blocked.claim_supports[0].metadata["scoped_discovery"]["excluded"][0]["reasons"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_raw_page", [False, True])
async def test_scoped_job_retries_initial_corpus_read_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_raw_page: bool,
) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    service = ScholarDeepSearchService(cas=cas)
    request = _job_request(cas, service)
    constraints = SearchConstraints(scoped_query=request, locale="uk")
    manager = DeepResearchJobManager(service=service, cas=cas, status_root=tmp_path / "jobs")
    read = cas.get_bytes

    def temporarily_unavailable(ref, *args, **kwargs):
        if (ref == request.corpus_ref and not missing_raw_page) or (
            missing_raw_page and getattr(ref, "kind", None) == "scholar.web_fetch_payload"
        ):
            raise OSError("temporary read failure")
        return read(ref, *args, **kwargs)

    with monkeypatch.context() as transient:
        transient.setattr(cas, "get_bytes", temporarily_unavailable)
        job = manager.submit(question=request.original_question, constraints=constraints)
        failed = await manager.wait(job, deadline_s=10)
        assert failed.status == "failed" and failed.checkpoint_artifact_id
        assert "corpus unavailable" in (failed.error or "")
    restored = DeepResearchJobManager(service=service, cas=cas, status_root=tmp_path / "jobs")
    resumed = await restored.resume(checkpoint_artifact_id=failed.checkpoint_artifact_id)
    status = await restored.wait(resumed, deadline_s=10)
    assert status.status == "completed", status.error
    assert status.result_bundle and status.result_bundle.brief.scoped_query == request
    assert len(status.result_bundle.snippets) == 1
    assert restored.read_current_support(resumed)["status"] == "blocked"


@pytest.mark.asyncio
async def test_scoped_job_rejects_claim_substitution_and_preserves_owner_distinctions(
    tmp_path: Path,
) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    service = ScholarDeepSearchService(cas=cas)
    request = _job_request(cas, service)
    other = request.owner_names[1].model_copy(update={"provenance_ref": "source:alternative"})
    request = request.model_copy(update={"owner_names": (*request.owner_names, other)})
    constraints = SearchConstraints(scoped_query=request, locale="uk")
    for supplied in (["Different proposition"], [request.original_question, "Additional claim"]):
        with pytest.raises(ValueError, match="scoped search claim"):
            await service.deep_search(
                question=request.original_question,
                constraints=constraints,
                claim_texts=supplied,
            )
    result = await service.deep_search(question=request.original_question, constraints=constraints)
    assert len(result.snippets) == 1
    assert len({node.node_id for node in result.query_graph.nodes}) == len(result.query_graph.nodes)
    assert {node.rationale for node in result.query_graph.nodes} == {
        request.owner_names[0].provenance_ref,
        other.provenance_ref,
    }


@pytest.mark.asyncio
async def test_scoped_job_does_not_expand_past_budget_or_discard_a_source_block(
    tmp_path: Path,
) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    service = ScholarDeepSearchService(cas=cas)
    request = _job_request(cas, service)
    limited = await service.deep_search(
        question=request.original_question,
        constraints=SearchConstraints(scoped_query=request, locale="uk"),
        budgets=SearchBudgetControls(max_search_queries=1),
    )
    assert limited.partial and not limited.snippets and len(limited.query_traces) == 1
    assert limited.query_graph.nodes[1].status == "pending"

    corpus = _bundle_for_source(cas)
    event = FetchSafetyEvent(
        event_id="blocked:1",
        url=str(corpus.sources[0].url),
        event_type="robots_or_policy_block",
        severity="block",
        message="Source unavailable for use",
    )
    corpus.fetch_safety_events = [event]
    restricted = request.model_copy(update={"corpus_ref": service.persist_bundle(corpus)})
    denied = await service.deep_search(
        question=request.original_question,
        constraints=SearchConstraints(scoped_query=restricted, locale="uk"),
    )
    assert not denied.sources and not denied.snippets
    assert denied.fetch_safety_events == [event]
    row = denied.claim_supports[0].metadata["scoped_discovery"]["excluded"][0]
    assert row["reasons"] == ["archived_source_block"]


@pytest.mark.asyncio
async def test_scoped_program_rename_uses_the_active_name_for_the_original_gap(
    tmp_path: Path,
) -> None:
    """An old question can find a new name only for the same program on its active dates."""
    cas = FileSystemCAS(tmp_path / "cas")
    service = ScholarDeepSearchService(cas=cas)
    seed = _job_request(cas, service)
    old = seed.owner_names[1].model_copy(
        update={
            "canonical_name": "First Shift",
            "valid_until": date(2024, 12, 31),
            "provenance_ref": "example:program-register:old",
        }
    )
    current = old.model_copy(
        update={
            "canonical_name": "Early Start",
            "valid_from": date(2025, 1, 1),
            "valid_until": date(2026, 1, 1),
            "provenance_ref": "example:program-register:renamed",
        }
    )
    corpus = _bundle_for_source(cas, text="Early Start participants reported a change in earnings.")
    citation = seed.citations[0].model_copy(
        update={
            "entity": current.model_copy(update={"provenance_ref": "example:study:2025"}),
            "quote_locale": "en",
            "source_id": corpus.sources[0].source_id,
            "snippet_id": corpus.snippets[0].snippet_id,
        }
    )
    question = "How did First Shift affect earnings?"
    request = seed.model_copy(
        update={
            "original_question": question,
            "owner_names": (old, current),
            "corpus_ref": service.persist_bundle(corpus),
            "citations": (citation,),
        }
    )

    async def lookup(on_date: date) -> WebEvidenceBundle:
        return await service.deep_search(
            question=question,
            constraints=SearchConstraints(
                locale="en",
                scoped_query=request.model_copy(update={"as_of": on_date}),
            ),
        )

    before = await lookup(date(2024, 12, 31))
    after = await lookup(date(2025, 1, 1))
    assert before.brief.question == after.brief.question == question
    assert [trace.query for trace in before.query_traces] == ["First Shift"]
    assert not before.snippets
    assert [trace.query for trace in after.query_traces] == ["Early Start"]
    assert [item.snippet_id for item in after.snippets] == [citation.snippet_id]
    assert old.entity_id == current.entity_id
    assert after.claim_supports[0].metadata["support_status"] == "unsupported"
    assert (
        after.claim_supports[0].metadata["scoped_discovery"]["annotation_basis"]
        == "consumer_asserted"
    )
    assert not verify_web_evidence_bundle(after, cas=cas, require_claim_support=True).passed

    before_request = request.model_copy(update={"as_of": date(2024, 12, 31)})
    after_request = request.model_copy(update={"as_of": date(2025, 1, 1)})
    before_ref = service.persist_bundle(before)
    after_ref = service.persist_bundle(after)
    assert service.load_scoped_result(before_ref, request=before_request) == (before, ())
    reopened, loaded = service.load_scoped_result(after_ref, request=after_request)
    assert reopened == after
    assert loaded == (citation,)
    assert type(loaded[0]) is ScopedCitation


@pytest.mark.asyncio
async def test_load_scoped_result_returns_only_actual_matches(tmp_path: Path) -> None:
    from polisyos.core.artifacts import load_core_json_artifact

    cas = FileSystemCAS(tmp_path / "cas")
    service = ScholarDeepSearchService(cas=cas)
    request = _job_request(cas, service)
    corpus = WebEvidenceBundle.model_validate(load_core_json_artifact(cas, request.corpus_ref))
    matched_snippet = corpus.snippets[0]
    excluded_snippet = matched_snippet.model_copy(update={"snippet_id": "snip.excluded-group"})
    corpus = corpus.model_copy(update={"snippets": [*corpus.snippets, excluded_snippet]})
    corpus_ref = service.persist_bundle(corpus)
    matched = request.citations[0]
    excluded = matched.model_copy(
        update={
            "snippet_id": excluded_snippet.snippet_id,
            "population_scope": "another-population",
        }
    )
    scoped_request = request.model_copy(
        update={"corpus_ref": corpus_ref, "citations": (matched, excluded)}
    )
    result = await service.deep_search(
        question=scoped_request.original_question,
        constraints=SearchConstraints(locale="uk", scoped_query=scoped_request),
    )
    discovery = result.claim_supports[0].metadata["scoped_discovery"]
    assert [row["snippet_id"] for row in discovery["candidates"]] == [matched.snippet_id]
    assert [row["snippet_id"] for row in discovery["excluded"]] == [excluded.snippet_id]
    assert "population_scope_mismatch" in discovery["excluded"][0]["reasons"]

    result_ref = service.persist_bundle(result)
    reopened, loaded = service.load_scoped_result(result_ref, request=scoped_request)
    assert reopened == result
    assert loaded == (matched,)
    assert type(loaded[0]) is ScopedCitation


@pytest.mark.asyncio
async def test_load_scoped_result_requires_exact_request_and_result_profile(
    tmp_path: Path,
) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    service = ScholarDeepSearchService(cas=cas)
    request = _job_request(cas, service)
    result = await service.deep_search(
        question=request.original_question,
        constraints=SearchConstraints(locale="uk", scoped_query=request),
    )
    result_ref = service.persist_bundle(result)
    assert result_ref.manifest_profile_sha256 is not None

    changed_scope = request.model_copy(update={"population_scope": "another-population"})
    with pytest.raises(ValueError, match="request mismatch"):
        service.load_scoped_result(result_ref, request=changed_scope)

    alternate_corpus_ref = service.persist_bundle(
        _bundle_for_source(cas, text="An unrelated local page.")
    )
    changed_corpus = request.model_copy(update={"corpus_ref": alternate_corpus_ref})
    with pytest.raises(ValueError, match="request mismatch"):
        service.load_scoped_result(result_ref, request=changed_corpus)

    wrong_profile = result_ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "0" * 64})
    with pytest.raises(ValueError):
        service.load_scoped_result(wrong_profile, request=request)


@pytest.mark.asyncio
async def test_load_scoped_result_reopens_the_exact_corpus_profile(tmp_path: Path) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    service = ScholarDeepSearchService(cas=cas)
    request = _job_request(cas, service)
    result = await service.deep_search(
        question=request.original_question,
        constraints=SearchConstraints(locale="uk", scoped_query=request),
    )
    bad_corpus_ref = request.corpus_ref.model_copy(
        update={"manifest_profile_sha256": "sha256:" + "0" * 64}
    )
    bad_request = request.model_copy(update={"corpus_ref": bad_corpus_ref})
    bad_brief = result.brief.model_copy(update={"scoped_query": bad_request})
    bad_graph = result.query_graph.model_copy(update={"brief": bad_brief})
    injected = result.model_copy(update={"brief": bad_brief, "query_graph": bad_graph})
    result_ref = _persist_unchecked_scoped_bundle(cas, injected)

    with pytest.raises(ValueError):
        service.load_scoped_result(result_ref, request=bad_request)


@pytest.mark.asyncio
async def test_load_scoped_result_rejects_injected_discovery_and_ambiguous_owner(
    tmp_path: Path,
) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    service = ScholarDeepSearchService(cas=cas)
    request = _job_request(cas, service)
    result = await service.deep_search(
        question=request.original_question,
        constraints=SearchConstraints(locale="uk", scoped_query=request),
    )
    injected = result.model_copy(deep=True)
    injected.claim_supports[0].metadata["scoped_discovery"]["candidates"][0]["query"] = (
        "Injected owner name"
    )
    injected_ref = _persist_unchecked_scoped_bundle(cas, injected)
    with pytest.raises(ValueError, match="replay mismatch"):
        service.load_scoped_result(injected_ref, request=request)

    duplicate_owner = request.owner_names[-1].model_copy(
        update={"provenance_ref": "source:second-program-register"}
    )
    ambiguous_request = request.model_copy(
        update={"owner_names": (*request.owner_names, duplicate_owner)}
    )
    ambiguous_result = await service.deep_search(
        question=ambiguous_request.original_question,
        constraints=SearchConstraints(locale="uk", scoped_query=ambiguous_request),
    )
    ambiguous_ref = service.persist_bundle(ambiguous_result)
    with pytest.raises(ValueError, match="owner is ambiguous"):
        service.load_scoped_result(ambiguous_ref, request=ambiguous_request)


def test_source_relationship_basis_and_target_replay_against_cas(tmp_path: Path) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    original = _bundle_for_source(cas)
    source = original.sources[0]
    target = source.model_copy(update={"source_id": "source:target"})
    relation = SourceRelationship(
        relation_id="relationship:repost:1",
        relation_type="reposts",
        target_source_id=target.source_id,
        basis_snippet_id=original.snippets[0].snippet_id,
        asserted_by="llm_candidate",
    )
    source_with_relation = source.model_copy(update={"source_relationships": [relation]})
    query = QueryNode(
        node_id="q1",
        query="minimum wage earnings",
        perspective="overview",
        query_mode="literal",
    )
    payload = original.model_dump(mode="python", exclude_none=True)
    payload.update(
        {
            "schema_version": "1.2",
            "query_graph": QueryGraph(
                brief=original.brief,
                nodes=[query],
                root_node_ids=[query.node_id],
            ),
            "sources": [source_with_relation, target],
        }
    )
    bundle = WebEvidenceBundle.model_validate(payload)

    result = validate_web_evidence_source_binding(bundle, cas=cas)

    assert result.passed is True
    assert result.source_relationship_basis_bound_ids == (relation.relation_id,)
    assert bundle.sources[0].source_relationships[0].assertion_status == "candidate_unverified"

    shifted_payload = dict(payload)
    shifted_payload["snippets"] = [
        original.snippets[0].model_copy(update={"start_char": original.snippets[0].start_char + 1})
    ]
    shifted = WebEvidenceBundle.model_validate(shifted_payload)
    shifted_result = validate_web_evidence_source_binding(shifted, cas=cas)
    assert shifted_result.passed is False
    assert f"source_relationship_basis_span_unbound:{relation.relation_id}" in (
        shifted_result.violations
    )
    assert shifted_result.source_relationship_basis_bound_ids == ()

    wrong_target = target.model_copy(update={"content_sha256": "0" * 64})
    wrong_target_payload = dict(payload)
    wrong_target_payload["sources"] = [source_with_relation, wrong_target]
    wrong_target_result = validate_web_evidence_source_binding(
        WebEvidenceBundle.model_validate(wrong_target_payload),
        cas=cas,
    )
    assert wrong_target_result.passed is False
    assert any(
        item == "source_relationship_target_unbound:relationship:repost:1"
        for item in wrong_target_result.violations
    )

    missing_target_payload = dict(payload)
    missing_target_payload["sources"] = [source_with_relation]
    with pytest.raises(ValueError, match="missing target source"):
        WebEvidenceBundle.model_validate(missing_target_payload)


def test_claim_support_keeps_relationship_when_other_source_span_supports_claim(
    tmp_path: Path,
) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    base = _bundle_for_source(cas)
    brief = ResearchBrief(question="minimum wage increased earnings")
    graph = QueryGraph(
        brief=brief,
        nodes=[QueryNode(node_id="q1", query=brief.question, perspective="root")],
        root_node_ids=["q1"],
    )
    claim = "minimum wage increased earnings for workers"
    owner = base.sources[0]
    target = SourceMetadata.model_validate(
        {
            **owner.model_dump(mode="python"),
            "source_id": "source:secondary-report",
            "url": "https://research.example/secondary-report",
            "domain": "research.example",
            "artifact_id": None,
            "raw_artifact_ref": None,
            "content_sha256": None,
        }
    )
    basis = base.snippets[0].model_copy(
        update={
            "snippet_id": "snip.repost-basis",
            "text": "Reposted from source at archive.",
            "start_char": 0,
            "end_char": len("Reposted from source at archive."),
        }
    )
    owner_claim = base.snippets[0].model_copy(
        update={
            "snippet_id": "snip.owner-claim",
            "text": claim,
            "start_char": 0,
            "end_char": len(claim),
        }
    )
    target_claim = owner_claim.model_copy(
        update={
            "snippet_id": "snip.target-claim",
            "source_id": target.source_id,
            "url": target.url,
        }
    )
    relation = SourceRelationship(
        relation_id="relationship:explicit-repost:source-pair",
        relation_type="reposts",
        target_source_id=target.source_id,
        basis_snippet_id=basis.snippet_id,
        asserted_by="source_text_candidate",
    )
    owner = owner.model_copy(update={"source_relationships": [relation]})
    snippets = [basis, owner_claim, target_claim]

    supports = _build_claim_supports(
        claim_texts=[claim], snippets=snippets, sources=[owner, target]
    )
    support = supports[0]
    assert basis.snippet_id not in support.snippet_ids
    assert set(support.source_ids) == {owner.source_id, target.source_id}
    assert support.source_relationship_ids == [relation.relation_id]

    bundle = WebEvidenceBundle(
        schema_version="1.2",
        bundle_id="bundle.repost-basis-not-claim-span",
        brief=brief,
        query_graph=graph,
        sources=[owner, target],
        snippets=snippets,
        claim_supports=supports,
    )
    assert bundle.claim_supports[0].source_relationship_ids == [relation.relation_id]

    stale_support = support.model_copy(
        update={
            "snippet_ids": [owner_claim.snippet_id],
            "source_ids": [owner.source_id],
            "query_node_ids": ["q1"],
        }
    )
    stale_payload = bundle.model_dump(mode="python")
    stale_payload["claim_supports"] = [stale_support.model_dump(mode="python")]
    with pytest.raises(ValueError, match="source relationship is not support-bound"):
        WebEvidenceBundle.model_validate(stale_payload)

    stripped_relationship_payload = bundle.model_dump(mode="python")
    stripped_relationship_payload["claim_supports"][0]["source_relationship_ids"] = []
    with pytest.raises(
        ValueError,
        match=r"schema 1\.2 claim support source relationships must match its citations",
    ):
        WebEvidenceBundle.model_validate(stripped_relationship_payload)


def test_legacy_query_without_claim_context_downgrades_in_schema_1_2() -> None:
    brief = ResearchBrief(question="legacy wage evidence")
    bundle = WebEvidenceBundle(
        schema_version="1.1",
        bundle_id="bundle.legacy-query-context",
        brief=brief,
        query_graph=QueryGraph(
            brief=brief,
            nodes=[QueryNode(node_id="legacy-query", query=brief.question, perspective="root")],
            root_node_ids=["legacy-query"],
        ),
        sources=[
            SourceMetadata(
                source_id="source:legacy",
                url="https://example.org/wage-study",
                domain="example.org",
            )
        ],
        snippets=[
            SourceSnippet(
                snippet_id="snippet:legacy",
                source_id="source:legacy",
                url="https://example.org/wage-study",
                query_node_id="legacy-query",
                perspective="root",
                text="Wage evidence.",
                start_char=0,
                end_char=15,
            )
        ],
        claim_supports=[
            ClaimSupportLink(
                claim_id="claim:wage",
                claim_text="Wage policy changes earnings.",
                snippet_ids=["snippet:legacy"],
                source_ids=["source:legacy"],
                support_score=0.5,
                metadata={"support_status": "supported"},
            )
        ],
    )

    projected = bundle._validated_schema_1_2_candidate()

    assert projected.schema_version == "1.2"
    assert projected.claim_supports[0].query_context_status == "not_established"
    assert projected.claim_supports[0].query_node_ids == []


def test_legacy_bundle_read_keeps_new_relationship_fields_absent() -> None:
    legacy = WebEvidenceBundle(
        schema_version="1.1",
        bundle_id="bundle.legacy-source-relations",
        brief=ResearchBrief(question="old source relation bytes"),
        query_graph=QueryGraph(brief=ResearchBrief(question="old source relation bytes")),
    )
    legacy_payload = legacy.model_dump(mode="json", exclude_none=True)
    restored = WebEvidenceBundle.model_validate(legacy_payload)

    assert restored.model_dump(mode="json", exclude_none=True) == legacy_payload
    assert "source_relationships" not in legacy_payload
    assert "query_node_ids" not in legacy_payload
    assert restored._validated_schema_1_2_candidate().schema_version == "1.2"
