"""Tests for KnowledgeToolkit (scientist/agent/knowledge_tools.py)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from polisyos.data_forge.domains.academic.knowledge.types import (
    CLAIM_VOCABULARY_PROJECTION_RULE_VERSION,
    ClaimLineageAuditPage,
    ClaimLineageAuditRecord,
    ClaimVocabularyLimitation,
    ClaimVocabularyProjectionBinding,
    ClaimVocabularySourceRowBinding,
    ParameterPrior,
    WorkSearchResult,
)
from polisyos.data_forge.domains.catalog.knowledge.types import DatasetSearchResult
from polisyos.ir.analytics.literature import VersionedClaimVocabularyEnvelope
from polisyos.lex.knowledge import LegalQueryProfileError
from polisyos.lex.knowledge.types import (
    LegalDocVersionResult,
    LegalFactResult,
    LegalProvisionResult,
    LegalReferenceEdgeResult,
    LegalSourceAnchor,
    LegalSourceBundle,
)
from polisyos.scientist.agent.knowledge_tools import KnowledgeToolkit


class _MockDatasetCatalog:
    """Minimal mock for DatasetCatalogGraph."""

    def search_datasets(self, query, *, domain_filter=None, top_k=10):
        return [
            DatasetSearchResult(
                id="ds-1",
                title=f"Mock dataset for {query}",
                publisher="mock",
                similarity=0.9,
            ),
        ]

    def find_by_polisyos_metric(self, metric_name, *, top_k=20):
        if metric_name == "gdp":
            return [
                DatasetSearchResult(
                    id="ds-gdp-1",
                    title="GDP Dataset",
                    publisher="worldbank",
                    polisyos_metrics=["gdp"],
                    similarity=1.0,
                ),
            ]
        return []

    def get_connector_params(self, dataset_id):
        if dataset_id == "ds-gdp-1":
            return {"type": "worldbank.wdi", "params": {"indicator_id": "NY.GDP.MKTP.CD"}}
        return None


class _MockScholarGraph:
    """Minimal mock for ScholarKnowledgeGraph."""

    def find_relevant_works(self, query, *, domain=None, top_k=20):
        return [
            WorkSearchResult(
                id="w-1",
                title=f"Study about {query}",
                year=2023,
                trust_score=0.8,
                similarity=0.9,
            ),
        ]

    def get_parameter_prior(
        self, variable, domain=None, country=None, *, prefer_simulation_ready=True
    ):
        del prefer_simulation_ready
        if variable == "min_wage_elasticity":
            return ParameterPrior(
                variable=variable,
                prior_mean=-0.1,
                prior_std=0.05,
                prior_low=-0.2,
                prior_high=0.0,
                n_studies=10,
                best_design="rct",
                as_calibration_prior={"distribution": "normal", "mean": -0.1, "std": 0.05},
            )
        return None

    def find_causal_evidence(self, cause, effect, *, min_trust=0.5, support_mode="exact"):
        del cause, effect, min_trust, support_mode
        return []

    def get_mechanism_evidence(self, mechanism_name, *, top_k=20):
        return []

    def audit_claim_lineage(self, *, status="all", cursor=None, limit=100):
        del cursor, limit
        source = ClaimVocabularySourceRowBinding(
            source_table="ac_causal_claims_raw",
            source_schema_version="legacy_v1",
            source_identity="claim-1|work-1",
            source_row_sha256="a" * 64,
        )
        binding = ClaimVocabularyProjectionBinding(
            projection_rule_version=CLAIM_VOCABULARY_PROJECTION_RULE_VERSION,
            subject_kind="claim_row",
            source_rows=(source,),
            projected_vocabulary_sha256="b" * 64,
        )
        return ClaimLineageAuditPage(
            items=(
                ClaimLineageAuditRecord(
                    id="claim-1",
                    work_id="work-1",
                    cause="x",
                    effect="y",
                    legacy_strength_label="moderate",
                    vocabulary=VersionedClaimVocabularyEnvelope(
                        cause="x",
                        effect="y",
                        legacy_strength_label="moderate",
                        record_extraction_mode="llm_legacy",
                    ),
                    projection_binding=binding,
                    limitations=(ClaimVocabularyLimitation.AMBIGUOUS_LEGACY_VOCABULARY,),
                ),
            ),
            total_identities=69_798,
            next_cursor="opaque-cursor",
            status_filter=status,
            projection_rule_version=CLAIM_VOCABULARY_PROJECTION_RULE_VERSION,
        )


class _MockLegalGraph:
    """Minimal mock for LegalKnowledgeGraph."""

    def __init__(self) -> None:
        self.jurisdiction_queries: list[str | None] = []

    def hybrid_search(
        self,
        query,
        *,
        top_k=20,
        trust_tier="grounded_fact",
        jurisdiction=None,
        domain=None,
        as_of=None,
        include_candidates=False,
    ):
        self.jurisdiction_queries.append(jurisdiction)
        return [
            LegalFactResult(
                fact_id="lf-1",
                subject_name="state",
                predicate="requires",
                object_name="license",
                fact_text=f"Mock legal fact for {query}",
                confidence=0.9,
                norm_type="obligation",
                trust_tier=trust_tier,
                jurisdiction=jurisdiction or "unresolved",
                top_domain=domain or "",
                doc_name="Mock law",
                doc_reestr_code="123",
                doc_id="doc-1",
                version_id="v-1",
                provision_anchor="art:1",
                provision_citation="стаття 1",
                source_quote_uk="Держава вимагає ліцензію.",
                similarity=0.95,
            )
        ]

    def hybrid_search_with_status(self, query, **kwargs):
        results = self.hybrid_search(query, **kwargs)
        return results, getattr(self, "query_profile_error", None)

    def search_provisions(self, query, *, top_k=10, min_similarity=0.3):
        return [
            LegalProvisionResult(
                provision_id="prov-1",
                doc_id="doc-1",
                version_id="v-1",
                doc_name="Mock law",
                doc_reestr_code="123",
                anchor_path="art:1",
                citation_label="стаття 1",
                kind="article",
                provision_text_preview=f"Provision for {query}",
                struct_kind="article",
                section_role="normative_unit",
                fallback_allowed_for_reasoning=True,
                similarity=0.8,
            )
        ]

    def find_legal_constraints(
        self, *, query=None, top_k=50, jurisdiction=None, domain=None, as_of=None
    ):
        return self.hybrid_search(
            query or "constraints",
            top_k=top_k,
            trust_tier="normative_fact",
            jurisdiction=jurisdiction,
            domain=domain,
            as_of=as_of,
        )

    def search_facts_with_threshold(
        self, metric, *, top_k=50, jurisdiction=None, domain=None, as_of=None
    ):
        return self.hybrid_search(
            metric,
            top_k=top_k,
            trust_tier="normative_fact",
            jurisdiction=jurisdiction,
            domain=domain,
            as_of=as_of,
        )

    def get_applicable_norms(self, *, domain=None, jurisdiction=None, as_of=None, top_k=100):
        return self.hybrid_search(
            domain or "norms",
            top_k=top_k,
            trust_tier="normative_fact",
            jurisdiction=jurisdiction,
            domain=domain,
            as_of=as_of,
        )

    def load_provisions_by_anchor(self, doc_id, anchors):
        del doc_id
        return [
            LegalSourceAnchor(
                doc_id="doc-1",
                version_id="v-1",
                anchor=anchors[0],
                citation_label="стаття 1",
                provision_text="Держава вимагає ліцензію.",
                struct_kind="article",
                section_role="normative_unit",
                legal_unit_subtype="core_normative_clause",
                route_class="reasoning",
                context_prefix=["Розділ I. Загальні положення"],
            )
        ]

    def load_doc_version_chain(self, *, doc_id=None, doc_family_id=None):
        del doc_family_id
        return [
            LegalDocVersionResult(
                doc_id=doc_id or "doc-1",
                doc_family_id="fam-1",
                version_id="v-1",
                doc_reestr_code="123",
                doc_name="Mock law",
                doc_type="law",
                doc_status="active",
                is_latest=True,
            )
        ]

    def load_appendix_context(self, doc_id, anchor, *, max_depth=4):
        del doc_id, anchor, max_depth
        return ["Додаток 1", "Таблиця 1"]

    def expand_reference_neighborhood(self, doc_id, anchors, *, max_hops=2):
        del max_hops
        return [
            LegalReferenceEdgeResult(
                source_doc_id=doc_id,
                source_anchor=anchors[0],
                target_doc_id="doc-2",
                target_anchor="art:5",
                relation_type="amends",
                resolution_status="resolved",
                resolution_confidence=0.9,
                ref_text_uk="див. статтю 5",
            )
        ]

    def load_source_bundle(
        self,
        *,
        doc_id,
        anchors,
        version_id=None,
        max_reference_hops=2,
        candidate_fact_ids=None,
        candidate_provision_ids=None,
    ):
        del max_reference_hops
        return LegalSourceBundle(
            bundle_id="bundle-1",
            doc_id=doc_id,
            version_id=version_id or "v-1",
            doc_name="Mock law",
            doc_reestr_code="123",
            source_family="law",
            primary_anchors=self.load_provisions_by_anchor(doc_id, anchors),
            appendix_context=self.load_appendix_context(doc_id, anchors[0]),
            reference_neighborhood=self.expand_reference_neighborhood(doc_id, anchors),
            version_chain=self.load_doc_version_chain(doc_id=doc_id),
            candidate_fact_ids=list(candidate_fact_ids or []),
            candidate_provision_ids=list(candidate_provision_ids or []),
        )

    def get_versioned_source_refs(self, *, doc_id=None, doc_family_id=None):
        return self.load_doc_version_chain(doc_id=doc_id, doc_family_id=doc_family_id)


def test_toolkit_no_graphs() -> None:
    toolkit = KnowledgeToolkit()
    assert not toolkit.has_dataset_catalog
    assert not toolkit.has_scholar_graph
    assert not toolkit.has_legal_graph
    assert toolkit.search_datasets("GDP") == []
    unavailable_search = toolkit.search_datasets_with_status("GDP")
    assert unavailable_search.results == []
    assert unavailable_search.search_mode is None
    assert unavailable_search.limitation_code == "catalog_unavailable"
    assert toolkit.get_parameter_prior("test") is None
    assert toolkit.find_causal_evidence("X", "Y") == []
    assert toolkit.audit_academic_claim_lineage() is None
    assert toolkit.search_legal_facts("ліцензія") == []


def test_toolkit_search_datasets() -> None:
    toolkit = KnowledgeToolkit(dataset_catalog=_MockDatasetCatalog())
    assert toolkit.has_dataset_catalog
    results = toolkit.search_datasets("GDP per capita")
    assert len(results) == 1
    assert "Mock dataset" in results[0].title


def test_toolkit_find_datasets_for_metric() -> None:
    toolkit = KnowledgeToolkit(dataset_catalog=_MockDatasetCatalog())
    results = toolkit.find_datasets_for_metric("gdp")
    assert len(results) == 1
    assert results[0].id == "ds-gdp-1"


def test_toolkit_get_dataset_connector() -> None:
    toolkit = KnowledgeToolkit(dataset_catalog=_MockDatasetCatalog())
    connector = toolkit.get_dataset_connector("ds-gdp-1")
    assert connector is not None
    assert connector["type"] == "worldbank.wdi"


def test_toolkit_search_evidence() -> None:
    toolkit = KnowledgeToolkit(scholar_graph=_MockScholarGraph())
    assert toolkit.has_scholar_graph
    results = toolkit.search_evidence("minimum wage")
    assert len(results) == 1
    assert "minimum wage" in results[0].title


def test_toolkit_forwards_typed_claim_lineage_audit() -> None:
    toolkit = KnowledgeToolkit(scholar_graph=_MockScholarGraph())

    page = toolkit.audit_academic_claim_lineage(
        status="not_established",
        cursor="incoming-cursor",
        limit=17,
    )

    assert page is not None
    assert page.status_filter == "not_established"
    assert page.total_identities == 69_798
    assert page.next_cursor == "opaque-cursor"
    item = page.items[0]
    assert item.vocabulary.design_family_hint is None
    assert item.vocabulary.design_family_hint_status.value == "not_established"
    assert item.vocabulary.evidence_strength is None
    assert item.vocabulary.evidence_strength_status.value == "not_established"
    assert item.projection_binding.source_rows[0].source_identity == "claim-1|work-1"


def test_toolkit_get_parameter_prior() -> None:
    toolkit = KnowledgeToolkit(scholar_graph=_MockScholarGraph())
    prior = toolkit.get_parameter_prior("min_wage_elasticity")
    assert prior is not None
    assert prior.prior_mean == -0.1
    assert prior.n_studies == 10
    assert prior.as_calibration_prior["distribution"] == "normal"


def test_toolkit_get_parameter_prior_missing() -> None:
    toolkit = KnowledgeToolkit(scholar_graph=_MockScholarGraph())
    prior = toolkit.get_parameter_prior("nonexistent_variable")
    assert prior is None


def test_toolkit_format_dataset_context() -> None:
    toolkit = KnowledgeToolkit(dataset_catalog=_MockDatasetCatalog())
    results = toolkit.search_datasets("GDP")
    text = toolkit.format_dataset_context(results)
    assert "AVAILABLE DATASETS" in text
    assert "Mock dataset" in text

    limited = [
        DatasetSearchResult(
            id="ds-text-only",
            title="Text-only candidate",
            search_mode="text",
            vector_refusal_code="query_encoder_generation_intent_mismatch",
        )
    ]
    limited_text = toolkit.format_dataset_context(limited)
    assert "vector search was refused" in limited_text
    assert "query_encoder_generation_intent_mismatch" in limited_text
    assert "remain candidates" in limited_text


def test_toolkit_format_evidence_context() -> None:
    toolkit = KnowledgeToolkit(scholar_graph=_MockScholarGraph())
    results = toolkit.search_evidence("minimum wage")
    text = toolkit.format_evidence_context(results)
    assert "ACADEMIC EVIDENCE" in text


def test_toolkit_format_prior_context() -> None:
    toolkit = KnowledgeToolkit(scholar_graph=_MockScholarGraph())
    prior = toolkit.get_parameter_prior("min_wage_elasticity")
    text = toolkit.format_prior_context(prior)
    assert "LITERATURE PRIOR" in text
    assert "-0.1" in text


def test_toolkit_legal_methods() -> None:
    graph = _MockLegalGraph()
    toolkit = KnowledgeToolkit(legal_graph=graph)
    assert toolkit.has_legal_graph

    facts = toolkit.search_legal_facts("ліцензія", domain="transport")
    assert len(facts) == 1
    assert facts[0].trust_tier == "grounded_fact"
    assert facts[0].top_domain == "transport"

    provisions = toolkit.search_legal_provisions("дозвіл")
    assert len(provisions) == 1
    assert provisions[0].struct_kind == "article"

    constraints = toolkit.find_legal_constraints(domain="transport")
    assert len(constraints) == 1
    assert constraints[0].trust_tier == "normative_fact"

    thresholds = toolkit.search_legal_thresholds("vat_rate")
    assert len(thresholds) == 1
    assert thresholds[0].trust_tier == "normative_fact"

    norms = toolkit.get_applicable_norms(domain="transport")
    assert len(norms) == 1
    assert norms[0].jurisdiction == "unresolved"
    assert graph.jurisdiction_queries == [None, None, None, None]

    scoped_facts = toolkit.search_legal_facts("ліцензія", jurisdiction="UA")
    assert scoped_facts[0].jurisdiction == "UA"
    assert graph.jurisdiction_queries[-1] == "UA"

    formatted = toolkit.format_legal_context(constraints)
    assert "LEGAL CONTEXT" in formatted
    assert "normative_fact" in formatted


def test_toolkit_policy_verified_legal_pack_methods() -> None:
    graph = _MockLegalGraph()
    toolkit = KnowledgeToolkit(legal_graph=graph)

    candidate_pack = toolkit.assemble_legal_candidate_pack("ліцензія", domain="transport")
    assert graph.jurisdiction_queries == [None, None]
    assert candidate_pack.fact_hits
    assert candidate_pack.provision_hits
    assert candidate_pack.fact_hits[0].doc_id == "doc-1"
    assert candidate_pack.anchor_coverage_hints["lf-1"] == ["art:1"]

    source_pack = toolkit.expand_legal_source_pack(
        candidate_pack, max_source_docs=10, max_reference_hops=2
    )
    assert len(source_pack.source_bundles) == 1
    bundle = source_pack.source_bundles[0]
    assert bundle.primary_anchors[0].context_prefix == ["Розділ I. Загальні положення"]
    assert bundle.reference_neighborhood[0].relation_type == "amends"

    loaded_bundle = toolkit.load_source_bundle(doc_id="doc-1", anchors=["art:1"])
    assert loaded_bundle is not None
    assert loaded_bundle.version_chain[0].is_latest is True

    appendix_context = toolkit.load_appendix_context("doc-1", "art:1")
    assert appendix_context == ["Додаток 1", "Таблиця 1"]

    versions = toolkit.get_versioned_source_refs(doc_id="doc-1")
    assert versions[0].version_id == "v-1"


class _TextOnlyLegalGraph(_MockLegalGraph):
    """Legal graph whose hybrid route falls back and vector routes refuse."""

    @property
    def query_profile_error(self):
        return LegalQueryProfileError("query_encoder_runtime_material_not_established")

    def search_provisions(self, query, *, top_k=10, min_similarity=0.3):
        del query, top_k, min_similarity
        raise self.query_profile_error


class _ConcurrentStatusLegalGraph(_MockLegalGraph):
    """Graph mock whose shared latest status cannot represent each query."""

    def __init__(self) -> None:
        super().__init__()
        self._barrier = Barrier(2)
        self.query_profile_error = None

    def hybrid_search(self, query, **kwargs):
        results = super().hybrid_search(query, **kwargs)
        self._barrier.wait(timeout=5)
        self.query_profile_error = LegalQueryProfileError("shared_latest_status")
        return results

    def hybrid_search_with_status(self, query, **kwargs):
        results = self.hybrid_search(query, **kwargs)
        return results, LegalQueryProfileError(f"query_{query}_refused")


def test_toolkit_candidate_pack_preserves_text_fallback_and_vector_refusals() -> None:
    toolkit = KnowledgeToolkit(legal_graph=_TextOnlyLegalGraph())

    # The direct Python compatibility method remains a list-returning candidate path.
    assert isinstance(toolkit.search_legal_facts("ліцензія"), list)

    candidate_pack = toolkit.assemble_legal_candidate_pack("ліцензія")
    statuses = {status.route: status for status in candidate_pack.legal_retrieval_status}

    assert candidate_pack.fact_hits
    assert statuses["hybrid_facts"].search_mode == "text"
    assert (
        statuses["hybrid_facts"].vector_refusal_code
        == "query_encoder_runtime_material_not_established"
    )
    assert statuses["constraints"].search_mode == "structured"
    assert statuses["constraints"].limitation_code is None
    assert statuses["provisions"].search_mode is None
    assert statuses["provisions"].limitation_code == (
        "query_encoder_runtime_material_not_established"
    )


def test_legal_search_status_stays_with_its_concurrent_query() -> None:
    toolkit = KnowledgeToolkit(legal_graph=_ConcurrentStatusLegalGraph())
    queries = ("alpha", "beta")

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = {
            query: executor.submit(toolkit.search_legal_facts_with_status, query)
            for query in queries
        }
        responses = {query: future.result(timeout=10) for query, future in futures.items()}

    for query, response in responses.items():
        assert response.results[0].fact_text == f"Mock legal fact for {query}"
        assert response.search_mode == "text"
        assert response.vector_refusal_code == f"query_{query}_refused"
