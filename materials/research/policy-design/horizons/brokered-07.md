# Bind a correction to the field it changes

## Decision

Treat an issuer correction as a new authorized source event with an exact rendition and an explicit target field. Keep a catalog refresh as candidate evidence. Reopen the policy claim only when the correction’s provision, scope, and effective interval overlap the field that claim selected. Preserve the earlier edition for an “as published” claim. An unchanged readback preserves an as-known field claim. Present-tense use also needs a fresh scope-and-time review for corrections.

## Confirmed observation

The official GovInfo PDF for HHS final rule FR Doc 2026-21943, 91 FR 67916, is the October 28, 2026 edition. It says the rule is effective December 28, with specified instructions taking effect January 1, 2027, and is signed at the end by HHS Secretary Robert F. Kennedy, Jr. On printed page 67997 the republished text of 45 CFR 170.405 includes paragraph (b)(2)(iv). [Official edition PDF](https://www.govinfo.gov/content/pkg/FR-2026-10-28/pdf/2026-21943.pdf) · [GovInfo record](https://www.govinfo.gov/app/details/FR-2026-10-28/2026-21943)

The separate official December 11 correction, FR Doc 2026-25282, says that paragraph was included in error and directs its removal. It is signed by HHS Executive Secretary Liesl I. Fowler and states its effective date is December 28. This is a separately signed, numbered issuer event targeting a specific provision. HHS characterizes the notice as a technical correction. PolicyOS should preserve that issuer statement as evidence and not independently decide its legal effect. [Official correction PDF](https://www.govinfo.gov/content/pkg/FR-2026-12-11/pdf/2026-25282.pdf) · [Correction record](https://www.govinfo.gov/app/details/FR-2026-12-11/2026-25282)

The Federal Register API readback for 2026-21943 reports `signing_date: null` and `corrections: []`, although the GovInfo edition is signed and the later correction cites the original. Its `page_views.last_updated` is December 29. Neither authenticates a signature or excludes corrections. FederalRegister.gov identifies its XML as unofficial and directs legal users to GovInfo’s official electronic edition. [API record](https://www.federalregister.gov/api/v1/documents/2026-21943.json) · [API documentation and legal-status statement](https://www.federalregister.gov/developers/documentation/api/v1)

## Existing PolicyOS path

`policy-engine/src/polisyos/data_forge/domains/legal/source_relation.py::persist_legal_source_attestation`, `persist_legal_source_relation`, and `read_legal_source_relation` bind one rendition to its citation target, provision, language, scope, purpose, audience, exact span, digest, and publication, knowledge, and effective times. Readback reopens the span through the rights journal and rechecks the configured publisher, URL, version, digest, and detached reviewer signature. The receipt is authoritative only for `selected_source_text` within its grant. It grants no republication right and establishes no current law, legal effect, or institutional authority. Either GovInfo PDF fits this generic route. No HHS-specific registration or correction producer was found in the inspected path.

`policy-engine/src/polisyos/lex/knowledge/threshold_review.py::LegalThresholdStatement` binds a separately reviewed condition to that source relation and exact edition. `LegalKnowledgeStore.resolve_rule_threshold` rechecks the corpus, source relation, signed statement, field, and requested scope and time. The read test `test_edited_rule_and_later_source_revocation_invalidate_selected_assessment` exercises an old edition, a later edition with a different threshold, and source revocation. It was read but not run. The source relation has no prior-edition correction edge. The correction-to-selected-field consumer bridge remains unestablished. No repository-wide absence is claimed.

PolicyOS has a separate outgoing current-status lookup. `LegalActionPublicationApplicabilityVerifier.replay` reopens a PolicyOS assessment and caps the result at local assessment, even when its action is admissible. The public-record verification described in `interactions/frontiers-03.md` likewise serves a PolicyOS record by its old identifier. Neither path registers an issuer correction to an incoming legal text.

## Two approaches and recommendation

A mutable latest-document row would lose which bytes supported an earlier claim, and the empty correction array cannot close the search for issued corrections. Reuse source relation and threshold review, adding a narrow binding from a verified correction artifact to its cited edition and affected provision. Keep original and correction artifacts, reviewer relation, selected claim, and any recomputed claim separate.

Bind the official bytes, document and edition IDs, correction ID, affected provision, field claim, jurisdiction, audience, purpose, source grant, reviewer provenance, rule version, and publication, knowledge, retrieval, and effective times. The output identifies the edition supporting the historical claim, verified later events, current claims needing review, and unchanged siblings. Metadata or an LLM reading cannot supply institutional authority.

## Interaction and discriminator

Put the field claim first, then the October edition and December correction on a dated timeline. Show “as published” and “correction received” separately. After verifying the correction relation and field match, reopen only the affected claim. Let a reviewer open either rendition, compare the provision, and resolve the field claim. Keep unaffected claims visible with their source and time. Provide a keyboard-focusable comparison and text description of the change. Do not rely on color or move focus. Reduced motion needs no transition effect.

A deciding replay uses the concrete dates above. The original edition supports the historical claim that the October text contained (b)(2)(iv). The verified December correction requires review of a present-tense claim about that provision from December 28 forward. A separate claim bound to an unaffected provision stays unchanged. If only `page_views.last_updated` changes, neither selected text claim changes. An unchanged official PDF digest through another transport is also a no-change control. A changed catalog `effective_on` or topic field without a matching issued source must remain candidate metadata.

Falsify this recommendation if the deployed source and legal-claim path already resolves issued correction relations, binds them to exact affected provisions, and replays only dependent claims while preserving the unchanged control.

**Pattern pass.** P01/P02 require the correction producer and claim bridge. P05/P32 keep exact text evidence inside its declared authority. P07/P08 preserve edition, rule, and time roles. P09 owns the reopened warning through resolution. P10/P37/P38 require a semantic field match and prevent catalog metadata from standing in for the property. No product tests or experiments were run.
