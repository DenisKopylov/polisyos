# Track source ancestry and review-error dependence separately

## Decision

Should multiple citations or reviews count independently when they share a fetched object, sample, or model error, or were found via the same index?

**Recommendation.** Keep source-origin, retrieval-channel, and reviewer-error dependence as separate relations. Count empirical support only across known source origins at a named study or population level. Keep a shared index visible as a coverage and omission dependency, but do not collapse demonstrably distinct studies solely because they came from it. Distinct agent names, providers, or citations do not prove independent judgment. Where ancestry or task-specific error dependence is unresolved, preserve that uncertainty and let no model vote add authority.

## Observed path

`policy-engine/src/polisyos/scholar/_impl/evidence.py::_source_family_tags_from_sources` groups sources using declared study and dataset IDs, content hashes, duplicate IDs, and fetch-parent artifact IDs. `_effective_support_by_claim` reports raw and effective support counts. An empirical source without recognized ancestry leaves `independence_status` at `overlap_unknown` and cannot add an effective family. `policy-engine/src/polisyos/scholar/search/source_lineage.py::build_scholar_source_lineage_projection` binds candidate relation endpoints and basis snippets to the bundle, while keeping those relations `candidate_unverified`, dependence `overlap_unknown`, and independent credit zero. `DeepResearchJobManager.read_current_support` reopens the persisted checkpoint, verifies exact source bytes, rebuilds the report, and rejects a canonical mismatch.

`policy-engine/tests/unit/scholar/search/test_live_source_dependence.py::test_stock_job_replays_source_clusters_and_unknown_ancestry` inspects three publications spanning two datasets. It expects raw support 3 and effective support 1. Adding a separate cohort raises effective support to 2. Removing ancestry consumption leaves source bytes and display metadata fixed, returns `overlap_unknown` with zero effective support, and makes the reader refuse replay. Both cohorts came from the same test index, so the fixture is evidence against collapsing every result from one search provider. The test trusts declared ancestry and does not independently confirm sample IDs.

The source schema carries provider and query text, plus author, citation-network, institution, and replication fields. Provider and query do not participate in the effective-family union. Author, citation, institution, and replication signals can appear in collapse-reason reporting but do not establish a shared family in `_source_family_tags_from_sources`. Byte binding can pass while a claimed study or participant lineage remains unverified. A targeted search found no Scholar lineage consumer in the dashboard. Its lineage surface is `consumer_missing` and `surface_missing`.

This extends [objection-00](objection-00.md)’s exact-subject check and [colab-00](colab-00.md)’s lineage point without repeating [colab-02](colab-02.md)’s allocation replay. P14 covers independence inflation. P37 covers unverified identity declarations. P32 covers byte binding without population proof. P15 keeps LLM reviews candidate-only.

## Distinguish the three dependencies

Cochrane uses a study as the unit of interest and groups its multiple reports. It warns that reports can lack common authors or disagree, and recommends linking them using several study characteristics. That is the right level for evidence-origin counting in this review setting, with unresolved identity kept explicit. [Cochrane Handbook, Chapter 5](https://www.cochrane.org/authors/handbooks-and-manuals/handbook/current/chapter-05)

W3C PROV separates entity derivation from agent responsibility. One reviewer’s activity does not prove a citation’s origin, while a derived source can remain dependent even when a new reviewer found it. [W3C PROV-DM](https://www.w3.org/TR/prov-dm/)

OpenLineage 1.56.0’s Lineage Job Facet records per-target source edges and avoids inferring a Cartesian product from every job input to every output. Reuse that edge discipline for query and source lineage. It describes data flow and does not certify statistical independence. [OpenLineage Lineage Job Facet, v1.56.0](https://openlineage.io/docs/spec/facets/job-facets/lineage/)

Kim et al. evaluated more than 350 LLMs across benchmark and resume-screening tasks. Model pairs chose the same wrong answer about 60% of the time on HELM when both were wrong. High accuracy and different providers did not guarantee distinct errors. This benchmark does not measure PolicyOS review error, so model diversity is no transferable correction factor. [Kim et al., “Correlated Errors in Large Language Models,” ICML 2025](https://proceedings.mlr.press/v267/kim25e.html)

## Replay and output

For each claim, retain exact source artifact and parent edges, revision, declared study and sample IDs with issuer, replication relation, query provider and index version, query/filter snapshot, and reviewer model/version, prompt, evidence context, and result. Record three visible ledger fields as `source_origin_status`, `retrieval_coverage_status`, and `reviewer_error_status`. Show raw and effective counts with named collapse or unknown reasons. Let reviewers expand one origin path or submit a `challenge lineage` request tied to the exact relation and source bytes. The request cannot change a count before a verifier or institution resolves it. PolicyOS can report bounded evidence and unresolved dependency, not certify nominally different reviews as institutionally independent.

A proposed replay would hold authors, page text, citations, query, provider, and visible reviewer IDs fixed. First bind three publication snapshots to one declared sample and a fourth to another. Expect raw 4 and effective 2. Then remove only the middle source’s parent/sample link. Expect `overlap_unknown`. It must not raise effective breadth. Keep a separately supported sibling claim unchanged as the negative control. A second task-specific replay would give one evidence packet to same-context reviewers and then different providers, measuring joint error on trusted adjudicated cases. Without that calibration, reviewer error independence remains `not_established`.

The proposal is falsified if missing ancestry creates new effective support, a changed parent is ignored by `read_current_support`, or the sibling claim changes. It also rejects over-collapse if the common search index erases the known separate cohort. Provider-based reviewer credit fails if held-out labels still show shared errors. All proposed replays and UI checks are unrun. A durable retrieval/error-dependence artifact is `artifact_missing`, its independent truth check is `verification_missing`, claim-detail presentation is `surface_missing`, and the mixed-provenance semantic replay is `semantic_test_missing`.
