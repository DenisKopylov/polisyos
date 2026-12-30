# Lex Knowledge

Related explanation: [Lex Pipeline](../../explanation/lex-pipeline.md).

Freshness: 2026-12-30 for amendment-window rule v2. 2026-10-14 for the original source review.
Owner: `@lex-owners` for runtime reads and the local amendment-window receipt; `@data-forge-owners` for published legal graph and embedding-generation production.
Historical source pin: `bafca83bff9ff49eef1466bc491a8420b5cd1dbb` for the original search and amendment-window rule v1 review.
Source of truth: `src/polisyos/lex/knowledge/search.py`, `src/polisyos/lex/knowledge/store.py`, `src/polisyos/lex/knowledge/types.py`, `src/polisyos/data_forge/read_api/legal.py`, `src/polisyos/core/contracts/epoch.py`, `src/polisyos/runtime/quality/semantic_epoch.py`, and the named tests below.
Evidence level: the original review inspected source and tests at the historical pin. The rule v2 checks exercise the local DuckDB producer, Runtime verification, and CAS readback. Official-source completeness and issuer authentication require separate evidence.

`LegalKnowledgeGraph` and `LegalKnowledgeStore` provide runtime read access to Data Forge's published legal graph. The DuckDB connection is opened read-only. Search matches, trust-tier filters, and vector similarity are retrieval signals; they do not verify an institution's act or turn candidate facts into legal authority.

## Search surfaces

| Surface | Entry points | Behavior and limits |
| --- | --- | --- |
| Vector search | `search_entities()`, `search_facts()`, `search_provisions()` | Requires a selected, complete, content-compatible local embedding generation and a compatible query profile/runtime bundle. A configured model label or API key alone does not admit vectors; unsupported requests raise a typed `LegalQueryProfileError`. |
| Hybrid fact search | `hybrid_search()` | Fuses vector and text results when vector admission succeeds. On typed vector refusal, returns the text results and retains the refusal on `query_profile_error`. |
| Text search | `text_search()` / `text_search_facts()` | Searches normalized fact text through DuckDB; it remains available without an admitted vector query. |
| Structured action search | `search_facts_by_action()` | Filters facts using the canonicalized legal action. This is a retrieval filter, not an official legal classification. |

The embedding admission path checks the selected generation against current graph members and its recorded encoder basis. See `src/polisyos/lex/knowledge/store.py` and `src/polisyos/data_forge/read_api/legal.py`; a present index file or a matching model name is not enough. The `grounded_fact` default trust filter is also a local graph field, not issuer authentication.

## Amendment-window receipt

Rule v2 reads the entire effective date as a calendar day (`YYYY-MM-DD`).
The owner projects typed SQL dates and timestamps to that day before writing
the snapshot. A text cell with a time suffix or an invalid date stays in
the snapshot verbatim. When visible, it leaves the affected chain unresolved.
It cannot establish an end for a predecessor. Other chains keep their own
assessments. Historical v1 receipts retain their original replay rule.

`LegalKnowledgeStore.resolve_amendment_window_denominator()` reads every row from the local `lex_amendments` table and joins scope values from `lex_facts`. It returns a content-addressed owner snapshot and a typed `LegalAmendmentWindowDenominatorReceipt`. The snapshot retains the source rows independently of the query. Missing owner tables and unresolved or ambiguous inputs produce an unresolved receipt with failure codes, and unresolved rows stay in the declared denominator.

The query keeps the valid-effect date, visibility knowledge cutoff, and purpose-admission cutoff distinct. A row is locally visible when its offset-aware `created_at` is no later than both cutoffs. An undeclared offset leaves visibility unresolved. Issuer publication, actual institutional knowledge, and purpose admission each require their own evidence. Rule v2 derives an amendment's end from the next visible start for the same document and anchor. The resulting window is half-open (`effective_from <= valid_effect_date < effective_to`) and extends forward when the visible chain has no successor. The receipt records that interval. See the active-version window in [NormPack](normpack.md#time-identity-and-replay).

`LexEpochBoundaryOwnerAdapter` requires v2 for fresh admissions. It reloads the snapshot, compares its content address, reconciles the assessment set and computed denominator against the exact bytes, and persists the snapshot and receipt before returning the boundary batch. As-issued v1 replay uses the ends recorded in the retained snapshot under the original rule version. The `independently_reconciled` label covers agreement between the receipt and its local owner snapshot.

## Reference

::: polisyos.lex.knowledge.search

::: polisyos.lex.knowledge.store

::: polisyos.lex.knowledge.types

## Code-inspected evidence

- Search admission and fallback: `src/polisyos/lex/knowledge/search.py`, `src/polisyos/lex/knowledge/store.py`, `tests/unit/remediation/test_emb_03.py::test_missing_and_mixed_intent_refuse_all_vector_tables_before_encode`, `tests/unit/remediation/test_emb_03.py::test_fresh_intent_still_requires_runtime_material_before_vector_search`, `tests/unit/remediation/test_emb_03.py::test_query_encoder_assets_must_match_before_encoding`, and `tests/unit/lex/test_knowledge_store_filters.py::test_legal_knowledge_store_hides_temporal_unknown_rows_for_as_of`.
- Local receipt and time cutoffs: `src/polisyos/lex/knowledge/store.py`, `src/polisyos/core/contracts/epoch.py::LegalAmendmentWindowDenominatorReceipt`, `tests/unit/lex/test_knowledge_store_filters.py::test_retroactive_row_differs_before_and_after_knowledge_cutoff`, `tests/unit/lex/test_knowledge_store_filters.py::test_missing_amendment_effective_window_stays_in_complete_denominator`, and `tests/unit/lex/test_knowledge_store_filters.py::test_unresolved_lex_window_partition_is_typed_and_verified`.
- Consumer-side snapshot reconciliation: `src/polisyos/runtime/quality/semantic_epoch.py::_verify_lex_snapshot`, `src/polisyos/runtime/quality/semantic_epoch.py::LexEpochBoundaryOwnerAdapter`, and the direct verifier calls in `tests/unit/lex/test_knowledge_store_filters.py::test_retroactive_row_differs_before_and_after_knowledge_cutoff`, `tests/unit/lex/test_knowledge_store_filters.py::test_missing_amendment_effective_window_stays_in_complete_denominator`, and `tests/unit/lex/test_knowledge_store_filters.py::test_unresolved_lex_window_partition_is_typed_and_verified`.

## Amendment rule checks

- Fresh v2 assessment and CAS readback at both cutoffs use `tests/unit/lex/test_knowledge_store_filters.py::test_amendment_successor_only_closes_predecessor_once_visible_at_both_cutoffs`.
- As-issued v1 replay and current admission refusal use `tests/unit/lex/test_knowledge_store_filters.py::test_issued_lex_v1_replays_and_refuses_current_admission`.
