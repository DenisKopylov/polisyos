# Citation identifiers and titles should locate evidence without standing in for its content

## Decision

Keep titles and IDs for bibliography matching and source opening. Let them support a policy proposition only when the producer identifies the field as operative content and binds it to the current source representation. Preserve lookup when source text is unavailable or stale, and leave substantive support unresolved. A claim about a record’s registered title can remain supportable through a current, provenance-bound metadata record. Semantic support does not establish publication authority.

## Confirmed implementation

`policy-engine/src/polisyos/scientist/validation/citation_faithfulness.py::build_policy_context_citation_faithfulness_report` adapts `applied_norms` and `selected_sources`. It builds lookup keys from IDs, refs, artifact IDs, or URLs, then separately chooses evidence text. Norm fallback order is `text`, `legal_text`, `summary`, `description`, `relevance_rationale`, `title`, then ref. Retrieval fallback is `text`, `snippet`, `summary`, `title`, `source_family`, then ref. `_index_evidence` resolves the citation key. `_classify_citation` uses the chosen text for lexical overlap and returns `supports` at 0.62 or higher unless another check blocks it. The adapter does not resolve or rehash source bytes. Its report names `provided_evidence_bytes_are_not_resolved_or_rehashed_here` as a false-pass limit.

Statuses such as `unavailable`, `missing`, and `failed` become `unverifiable`. `stale` is absent from `_UNVERIFIABLE_STATUSES`, and missing fetch status defaults to `ok`. Date mismatch requires a claim date plus an effective or publication bound. A title-only row marked `stale` can still reach text classification. The neighboring `evaluate_span_claim_entailment` rejects a span labelled `title` or `heading`, but it is a candidate diagnostic and does not read source bytes.

`nl_pipeline.py` persists the report with final-claim, normative-applicability, and retrieval-trace inputs, passes it to `build_policy_grounding_matrix_report(... enforce_claim_support_semantics=True)`, and emits its ref and status. Failed reports become grounding issues. Report status also populates provider observations, whose failure-rate thresholds can trigger review or demotion in `scientist/orchestration/llm/provider_quality.py`. These are quality consumers, not a publication signature or an institution’s legal determination.

`decisions2-02.md` already covers source-bound checks for claim revisions. `assistance-00.md` and `vintage-07.md` distinguish artifact identity and data vintage from a usable current basis. This note narrows that work to text-role fallback. The main synthesis and follow-up do not analyze this specific case.

## Research and design choice

The [2025 DOI Handbook, §§1.2–1.3](https://www.doi.org/doi-handbook/DOI_Handbook_Final.pdf#page=10) says a DOI identifies a referent and resolves to resources or metadata, while no definitive information about the referent follows from the DOI name alone. [Crossref’s REST API documentation](https://www.crossref.org/documentation/retrieve-metadata/rest-api/) describes deposited bibliographic metadata and DOI lookup. These support identity and record description, not claim entailment.

[SciFact](https://aclanthology.org/2020.emnlp-main.609/) labels scientific claims against evidence-containing abstracts and records rationales. Its [data format and example](https://github.com/allenai/scifact/blob/master/doc/data.md) separate `title`, `abstract`, and `doc_id`. One claim cites three documents but has annotated evidence in only two. The [repository’s `abstract_retrieval/oracle.py`](https://github.com/allenai/scifact/blob/master/verisci/inference/abstract_retrieval/oracle.py) uses evidence IDs as retrieval candidates and a separate cited-ID fallback for a not-enough-information case. This is an examined OSS function and matching example. [FEVER](https://aclanthology.org/N18-1074/) also requires sentence evidence for support or refutation. Both are NLP studies, not policy-authority standards.

The [W3C Web Annotation Data Model](https://www.w3.org/TR/annotation-model/#text-quote-selector) binds a selection to exact text. It warns that text positions are brittle when the resource changes, so version or state matters. Retain a content hash and exact span where permitted, then resolve them against the source version. A title can support a claim about the title through verified metadata.

One option retains fallback text and tightens fetch status, but an identifier or metadata phrase can still score highly. I recommend preserving reference indexing while separating metadata from source text in this adapter. Substantive support requires source-version and span provenance. Title and ID claims use a verified metadata record. When neither basis is current, return `unverifiable`. This keeps the artifact and consumers while separating citation lookup, entailment, and publication authority.

## Deciding replay and patterns

Exact synthetic input: public legal claim `The rule authorizes a universal grant for all firms.`, ref `norm.ua.credit`, and an applied norm with that ID, an identical `title`, no body or summary, and `fetch_status="stale"`. Static tracing predicts lexical overlap 1.0, `supports`, and report `pass`. I did not run it. Keep the ref resolvable but leave substantive support unresolved until current source content is verified.

Keep the claim and ref fixed, then supply a current legal-text excerpt bound to source version and span. Support should remain. As a metadata control, claim only that the record has its registered title and provide a current metadata binding. That claim should remain supportable. Falsify this recommendation if production shows the title field is itself a verified operative source span and its content binding survives unavailable or stale source access.

Pattern pass: P10 covers semantic adequacy, P08 time roles, P05 authority boundaries, P32/P37 resolved content-bound evidence, and P38 the gap between entailment and lexical overlap. The report artifact and status consumers are wired. Source-version verification here is `verification_missing`, and the fallback semantic control is `semantic_test_missing`. No code or tests were changed.
