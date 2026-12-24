"""Replay actual Scholar research checkpoints against exact fetched bytes."""

from __future__ import annotations

import json
from hashlib import sha256
from urllib.parse import urlparse

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.scholar._impl import evidence
from polisyos.scholar.api import ScholarService
from polisyos.scholar.search.fetcher import _extract_title_and_text
from polisyos.scholar.search.models import (
    FetchResult,
    SearchBudgetControls,
    SearchConstraints,
    WebSearchHit,
)
from polisyos.scholar.search.providers import ProviderFailoverPolicy
from polisyos.scholar.search.service import ScholarDeepSearchService
from polisyos.scholar.search.source_binding import validate_web_evidence_source_binding
from polisyos.scholar.search.source_lineage import ScholarSourceLineageProjection
from polisyos.scientist.evidence.source_quality import build_source_quality_evidence_report

_CLAIM = "credit grants increased firm survival"
_ORIGINS = {
    "preprint": ("cohort-a",),
    "article": ("cohort-a", "cohort-b"),
    "reprint": ("cohort-b",),
    "next_version": ("cohort-b",),
    "independent": ("cohort-c",),
    "model_1": ("model-a",),
    "model_2": ("model-b",),
}


class _ExplicitRelationsIndex:
    name = "bounded-explicit-relations-index"

    async def search(self, query, *, constraints, max_results, timeout_s):
        names = (
            "original",
            "ukrainian_repost",
            "spanish_summary",
            "same_name_other_region",
            "unmarked_link",
            "dangling_target",
        )
        return [
            WebSearchHit(
                url=f"https://research.example/{name}",
                title="C17 credit support",
                provider=self.name,
                query=query,
                rank=index,
                source_type="academic",
                underlying_study_id=f"study:{name}",
            )
            for index, name in enumerate(names[:max_results])
        ]


async def _fetch_explicit_relation_page(url, *, cache, source_type_hint, **_kwargs):
    name = urlparse(url).path.removeprefix("/")
    pages = {
        "original": (
            "<article><h1>C17 credit support</h1>"
            "<p>The C17 credit support improved firm survival in this study.</p></article>"
        ),
        "ukrainian_repost": (
            "<article><h1>C17 кредитна підтримка</h1>"
            "<p>C17 credit support improved firm survival.</p>"
            "<p>Перепубліковано з "
            "<a href='https://research.example/original'>оригінальної публікації</a>.</p>"
            "</article>"
        ),
        "spanish_summary": (
            "<article><h1>C17 credit support</h1>"
            "<p>C17 credit support improved firm survival.</p>"
            "<p>Resumen del informe original: "
            "<a href='https://research.example/original'>C17 report</a>.</p></article>"
        ),
        "same_name_other_region": (
            "<article><h1>C17 credit support</h1>"
            "<p>The C17 credit support improved firm survival in a separate region and cohort."
            "</p></article>"
        ),
        "unmarked_link": (
            "<article><h1>C17 credit support</h1>"
            "<p>C17 credit support improved firm survival.</p>"
            "<p>Read more about this topic at "
            "<a href='https://research.example/original'>the original report</a>.</p></article>"
        ),
        "dangling_target": (
            "<article><h1>C17 credit support</h1>"
            "<p>C17 credit support improved firm survival.</p>"
            "<p>Summary of the other report: "
            "<a href='https://research.example/not-fetched'>C17 report</a>.</p></article>"
        ),
    }
    raw = (
        "<html><head><title>C17 credit support</title></head>" + pages[name] + "</html>"
    ).encode()
    title, text = _extract_title_and_text(raw, mime="text/html", final_url=url)
    result = FetchResult(
        url=url,
        final_url=url,
        title=title,
        text=text,
        content_type="text/html",
        source_type=source_type_hint,
        content_sha256=sha256(raw).hexdigest(),
    )
    return cache.put(result, raw_bytes=raw).to_fetch_result()


class _LocalPublicationIndex:
    name = "bounded-publication-index"

    def __init__(self, names: tuple[str, ...]) -> None:
        self.names = names

    async def search(self, query, *, constraints, max_results, timeout_s):
        return [
            WebSearchHit(
                url=f"https://research.example/{name}",
                title=name,
                provider=self.name,
                query=query,
                rank=idx,
                source_type="model_output" if name.startswith("model") else "academic",
                dataset_ids=list(_ORIGINS[name]),
            )
            for idx, name in enumerate(self.names[:max_results])
        ]


async def _fetch_local_publication(url, *, cache, source_type_hint, **_kwargs):
    name = urlparse(url).path.removeprefix("/")
    # Distinct bytes and publication IDs even for publications of the same study.
    raw = f"<article><h1>{name}</h1><p>{_CLAIM}. DOI example/{name}.</p></article>".encode()
    mime = "text/html"
    title, text = _extract_title_and_text(raw, mime=mime, final_url=url)
    result = FetchResult(
        url=url,
        final_url=url,
        title=title,
        text=text,
        content_type=mime,
        source_type=source_type_hint,
        content_sha256=sha256(raw).hexdigest(),
    )
    cache.put(result, raw_bytes=raw)
    return result


@pytest.mark.asyncio
async def test_search_emits_explicit_source_link_candidates_to_claim_audit(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(
        "polisyos.scholar.search.service.fetch_open_page",
        _fetch_explicit_relation_page,
    )
    cas = FileSystemCAS(tmp_path / "cas")
    service = ScholarService(
        fact_log_root=tmp_path / "events",
        web_search_service=ScholarDeepSearchService(
            provider_policy=ProviderFailoverPolicy([_ExplicitRelationsIndex()]),
            cas=cas,
        ),
    )
    claim = "C17 credit support improved firm survival"
    bundle = await service.web_search_service.deep_search(
        question=claim,
        claim_texts=[claim],
        constraints=SearchConstraints(
            allowed_domains=["research.example"],
            locale="uk-UA",
        ),
        budgets=SearchBudgetControls(
            max_search_queries=1,
            max_fetch_pages=6,
            max_depth=0,
        ),
    )

    binding = validate_web_evidence_source_binding(bundle, cas=cas, require_all_sources=True)
    assert binding.passed is True
    sources = {source.title: source for source in bundle.sources}
    by_url = {str(source.url).rsplit("/", 1)[-1]: source for source in bundle.sources}
    original = by_url["original"]
    ukrainian = by_url["ukrainian_repost"]
    summary = by_url["spanish_summary"]
    same_name = by_url["same_name_other_region"]
    unmarked = by_url["unmarked_link"]
    dangling_target = by_url["dangling_target"]

    assert len(sources) == 1
    assert len(ukrainian.source_relationships) == 1
    assert ukrainian.source_relationships[0].relation_type == "reposts"
    assert ukrainian.source_relationships[0].target_source_id == original.source_id
    assert ukrainian.source_relationships[0].assertion_status == "candidate_unverified"
    assert len(summary.source_relationships) == 1
    assert summary.source_relationships[0].relation_type == "summarizes"
    assert summary.source_relationships[0].target_source_id == original.source_id
    assert not same_name.source_relationships
    assert not unmarked.source_relationships
    assert not dangling_target.source_relationships

    support = bundle.claim_supports[0]
    assert set(support.source_relationship_ids) == {
        ukrainian.source_relationships[0].relation_id,
        summary.source_relationships[0].relation_id,
    }
    report = evidence.build_scholar_academic_evidence_report_from_web_bundle(
        scholar_evidence_ref="sha256:" + "a" * 64,
        bundle=bundle,
        corpus_snapshot_ref="corpus-explicit-source-links",
        lineage_ref="lineage-explicit-source-links",
        source_binding_status="recomputed",
        source_bytes_store=cas,
    )
    audit_support = report["support_links"][0]
    assert audit_support["raw_support_count"] == 6
    assert audit_support["effective_support_count"] == 3
    assert audit_support["independence_status"] == "overlap_unknown"
    assert all(
        row["effective_source_count"] == row["raw_source_count"] == 1
        for row in report["dependence_records"]
    )
    persisted_lineage = report["source_lineage"]
    assert persisted_lineage["bundle_id"] == bundle.bundle_id
    persisted_relations = {row["relation_id"]: row for row in persisted_lineage["records"]}
    assert set(persisted_relations) == set(support.source_relationship_ids)
    assert {row["source_binding_status"] for row in persisted_relations.values()} == {"recomputed"}
    assert {row["dependency_status"] for row in persisted_relations.values()} == {"overlap_unknown"}
    assert all(row["independent_evidence_credit"] == 0 for row in persisted_relations.values())
    legacy_bundle = bundle.model_copy(deep=True)
    legacy_bundle.sources = [
        source.model_copy(update={"source_relationships": []}) for source in bundle.sources
    ]
    legacy_bundle.claim_supports = [
        support.model_copy(update={"source_relationship_ids": []})
        for support in bundle.claim_supports
    ]
    legacy_report = evidence.build_scholar_academic_evidence_report_from_web_bundle(
        scholar_evidence_ref="sha256:" + "b" * 64,
        bundle=legacy_bundle,
        corpus_snapshot_ref="corpus-legacy-source-links",
        lineage_ref="lineage-legacy-source-links",
        include_source_lineage=False,
    )
    assert "source_lineage" not in legacy_report
    projection = ScholarSourceLineageProjection.model_validate_json(
        json.dumps(report["source_lineage"])
    )
    for substituted in (
        projection.model_copy(update={"records": projection.records[1:]}),
        projection.model_copy(
            update={
                "records": (
                    projection.records[0].model_copy(update={"claim_ids": ("another-claim",)}),
                    *projection.records[1:],
                )
            }
        ),
    ):
        with pytest.raises(ValueError, match="source_quality_lineage_bundle_binding_mismatch"):
            build_source_quality_evidence_report(
                bundle=bundle, source_lineage=substituted, source_bytes_store=cas
            )
    with pytest.raises(ValueError, match="source_quality_lineage_bundle_binding_mismatch"):
        build_source_quality_evidence_report(bundle=bundle, source_lineage=projection)
    quality = build_source_quality_evidence_report(
        bundle=bundle,
        source_lineage=projection,
        source_bytes_store=cas,
    )
    assert quality.bundle_id == bundle.bundle_id
    assert quality.candidate_lineage_status == "overlap_unknown"
    quality_by_id = {row.relation_id: row for row in quality.candidate_lineage_records}
    assert set(quality_by_id) == set(support.source_relationship_ids)
    assert {row.source_binding_status for row in quality.candidate_lineage_records} == {
        "recomputed"
    }
    assert {row.dependency_status for row in quality.candidate_lineage_records} == {
        "overlap_unknown"
    }
    assert all(row.independent_evidence_credit == 0 for row in quality.candidate_lineage_records)
    assert quality.source_quality_report["summary"]["independent_source_count"] == 0

    mutated = bundle.model_copy(deep=True)
    basis_id = ukrainian.source_relationships[0].basis_snippet_id
    mutated.snippets = [
        snippet.model_copy(update={"text": snippet.text + " changed"})
        if snippet.snippet_id == basis_id
        else snippet
        for snippet in mutated.snippets
    ]
    mutated_binding = validate_web_evidence_source_binding(mutated, cas=cas)
    assert mutated_binding.passed is False
    assert any(
        violation.startswith("source_relationship_basis_span_unbound:")
        for violation in mutated_binding.violations
    )
    mutated_quality = build_source_quality_evidence_report(
        bundle=mutated,
        source_bytes_store=cas,
    )
    assert mutated_quality.candidate_lineage_status == "not_established"
    assert all(
        row.source_binding_status == "not_established"
        and row.dependency_status == "not_established"
        and row.independent_evidence_credit == 0
        for row in mutated_quality.candidate_lineage_records
    )

    persisted_ref = service.web_search_service.persist_bundle(bundle)
    persisted = json.loads(cas.get_bytes(persisted_ref))
    persisted_sources = {source["source_id"]: source for source in persisted["sources"]}
    assert (
        persisted_sources[ukrainian.source_id]["source_relationships"][0]["relation_id"]
        == ukrainian.source_relationships[0].relation_id
    )
    assert (
        persisted_sources[ukrainian.source_id]["source_relationships"][0]["assertion_status"]
        == "candidate_unverified"
    )
    assert (
        persisted_sources[ukrainian.source_id]["source_relationships"][0]["target_source_id"]
        == original.source_id
    )


@pytest.mark.asyncio
async def test_research_job_persists_and_replays_candidate_source_lineage(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "polisyos.scholar.search.service.fetch_open_page",
        _fetch_explicit_relation_page,
    )
    cas = FileSystemCAS(tmp_path / "cas")
    service = ScholarService(
        fact_log_root=tmp_path / "events",
        web_search_service=ScholarDeepSearchService(
            provider_policy=ProviderFailoverPolicy([_ExplicitRelationsIndex()]),
            cas=cas,
        ),
    )
    job_id = service.submit(
        cas,
        question=_CLAIM,
        claim_texts=[_CLAIM],
        constraints=SearchConstraints(allowed_domains=["research.example"]),
        budgets=SearchBudgetControls(max_search_queries=1, max_fetch_pages=6, max_depth=1),
    )
    status = await service.wait(cas, job_id)
    assert status.status == "completed", status.error

    replayed = service.read_current_support(cas, job_id)
    [repost, summary] = replayed["source_lineage"]["records"]
    assert {repost["relation_type"], summary["relation_type"]} == {"reposts", "summarizes"}
    assert {repost["source_binding_status"], summary["source_binding_status"]} == {"recomputed"}
    assert repost["independent_evidence_credit"] == summary["independent_evidence_credit"] == 0

    from polisyos.scholar.search import jobs

    load = jobs.load_core_json_artifact

    def remove_lineage(store, ref):
        payload = load(store, ref)
        if ref.kind == "scholar.academic_evidence":
            return {name: value for name, value in payload.items() if name != "source_lineage"}
        return payload

    monkeypatch.setattr(jobs, "load_core_json_artifact", remove_lineage)
    with pytest.raises(ValueError, match="scholar_support_dependency_replay_mismatch"):
        service.read_current_support(cas, job_id)


@pytest.mark.asyncio
async def test_stock_job_replays_source_clusters_and_unknown_ancestry(monkeypatch, tmp_path):
    monkeypatch.setattr("polisyos.scholar.search.service.fetch_open_page", _fetch_local_publication)
    cas = FileSystemCAS(tmp_path / "cas")

    def read(job_id):
        return ScholarService(fact_log_root=tmp_path / "events").read_current_support(
            FileSystemCAS(cas.root), job_id
        )

    async def run(names: tuple[str, ...]):
        provider = _LocalPublicationIndex(names)
        runner = ScholarService(
            fact_log_root=tmp_path / "events",
            web_search_service=ScholarDeepSearchService(
                provider_policy=ProviderFailoverPolicy([provider]), cas=cas
            ),
        )
        job_id = runner.submit(
            cas,
            question=_CLAIM,
            claim_texts=[_CLAIM],
            constraints=SearchConstraints(allowed_domains=["research.example"]),
            budgets=SearchBudgetControls(
                max_search_queries=1, max_fetch_pages=len(names), max_depth=1
            ),
        )
        status = await runner.wait(cas, job_id)
        assert status.status == "completed", status.error
        return job_id, read(job_id)

    cohort = ("preprint", "article", "reprint")
    _, base = await run(cohort)
    assert len(base["dependence_records"]) == 1
    assert base["dependence_records"][0]["raw_source_count"] == 3
    assert base["support_links"][0]["effective_support_count"] == 1

    _, repeated = await run((*cohort, "next_version", "model_1", "model_2"))
    assert repeated["support_links"][0]["raw_support_count"] == 6
    assert repeated["support_links"][0]["effective_support_count"] == 1
    assert (
        repeated["support_links"][0]["independence_status"]
        == base["support_links"][0]["independence_status"]
        == "declared_ancestry_resolved"
    )

    _, expanded = await run((*cohort, "independent"))
    assert expanded["support_links"][0]["effective_support_count"] == 2
    assert sorted(row["raw_source_count"] for row in expanded["dependence_records"]) == [1, 3]

    # Disable ancestry consumption, keeping provider metadata, raw bytes,
    # publication IDs and report schema unchanged.
    with monkeypatch.context() as removal:
        removal.setattr(evidence, "_has_study_ancestry", lambda _source: False)
        removed_job, removed = await run(cohort)
    assert {row["source_id"]: row["raw_artifact_ref"] for row in base["selected_sources"]} == {
        row["source_id"]: row["raw_artifact_ref"] for row in removed["selected_sources"]
    }
    assert [row["dataset_ids"] for row in base["selected_sources"]] == [
        row["dataset_ids"] for row in removed["selected_sources"]
    ]
    assert removed["support_links"][0]["raw_support_count"] == 3
    assert removed["support_links"][0]["effective_support_count"] == 0
    assert removed["support_links"][0]["independence_status"] == "overlap_unknown"
    assert all(row["ancestry_status"] == "unknown" for row in removed["dependence_records"])
    with pytest.raises(ValueError, match="scholar_support_dependency_replay_mismatch"):
        read(removed_job)
