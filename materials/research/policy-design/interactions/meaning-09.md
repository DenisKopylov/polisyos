# A copied public claim needs a bounded citation envelope

## Decision

Keep the exact whole-record URL and JSON download. Add an optional citation action on each verified claim card, assembled from existing signed and verified data. A detached quotation should identify its claim, issuer, document version, use limits, and path back for rechecking. It cites the public statement only. It establishes no current policy authority, policy performance, complete public history, first publication, or supporting evidence.

This is distinct from [meaning-07.md](meaning-07.md), which covers live status and transitions. Here, citation context must survive outside the page.

## Confirmed path

`PublicDecisionViewerPage` in `policy-engine/apps/runtime-dashboard/src/features/runs/routes/PublicDecisionViewerPage.tsx` serves `/public/decisions/:signedId`. It displays record ID, digest, issuer, issue time, signature and key status, optional signature-window observation, permitted and denied uses, limitations, and claim text and status. Claim cards do not display `claim_id` or offer citation copy. `PublicDocumentDownload` makes a second no-store request, checks the SHA-256 digest in `api/publicDecisionVerification.ts::fetchVerifiedPublicDocument`, then saves `public-decision.json`.

`policy-engine/src/polisyos/runtime/http/routes/public_decisions.py::verify_public_decision_record` negotiates the document media type and calls `PublicDecisionVerificationService.verified_public_document`. The service re-verifies the record, canonically serializes its admitted `public_document`, and returns bytes only when the digest matches. Use limits and limitations are in those bytes, while issuer, issue time, digest, and read-time key context are separate. The route test rejects changed bytes.

The public profile says `gph_` handles preserve JSON relations only. They are neither CAS addresses nor evidence retrieval URLs, and each projection creates its own mapping. Public evidence obtainability and indefinite durability are explicitly unestablished. A claim locator must bind record ID, digest, and that record’s handle. It identifies the statement, not its evidence.

`copyShareLink` serves run, comparison, evidence, and Lex views by copying a URL. The decision page does not call it. No Web Share or social destination is wired on this route. The generic helper carries no claim identity or digest.

## Alternatives and evidence

Keeping only the record URL and exact JSON preserves a clear identity boundary. Its weakness is that a copied sentence lacks concise claim, issuer, date, and digest context.

A generated citation can reuse admitted fields without changing signed bytes. FORCE11 calls for unique identification, access, provenance, fixity, and specificity down to the version or portion that supports a claim ([Joint Declaration of Data Citation Principles](https://force11.org/info/joint-declaration-of-data-citation-principles-final/)). The Australian Government Style Manual varies reference fields by source type and includes author or agency, title, publisher, publication date, and access date ([documentary note style](https://www.stylemanual.gov.au/referencing-and-attribution/documentary-note)). W3C’s `TextQuoteSelector` uses exact text and nearby prefix/suffix, with a warning that matches can remain ambiguous ([Selectors and States](https://www.w3.org/TR/selectors-states/)). Crossref places correction and retraction status near published work, but relies on owners to maintain update metadata and cannot update detached copies ([Crossmark](https://www.crossref.org/documentation/crossmark/), [registering updates](https://support.crossref.org/hc/en-us/articles/115000501246-Crossmark-registering-updates)). W3C PROV-O offers useful terms for the cited entity, generating activity, and responsible agents ([PROV-O](https://www.w3.org/TR/prov-o/)). These are design precedents.

## Proposed interaction and limits

Place a keyboard-operable “Copy claim citation” button on each verified card. Generate plain text from `record_id`, `public_document_digest`, `issuer_id`, `issued_at`, promoted `rule_version`, document `schema_version`, and the claim’s ID and exact text. Include use limits and record URL. This text is no new signature or portable attestation. The handle is meaningful only inside its record and digest. A deep link must verify all three against the fetched document before resolving the claim. Cross-version identity is unestablished.

Keep issue time distinct from `signature_window.observed_at`. The response has no general verification-read timestamp, so include current status only when a named observation time is present. Otherwise link back for a fresh check. On transport failure, reuse only a previously admitted snapshot within disclosure policy and local TTL. This route exposes no TTL, so absent a defined one copy only the unresolved URL. Fresh refusal, revocation, or untrusted response leaves only the unresolved URL. Never imply that screenshots, pasted text, or downloaded attachments update themselves.

Announce copy success politely and errors as alerts. Show the claim handle and use limits as text, allow hashes to wrap, and use no motion. Start with the whole claim. Arbitrary substring citations add selector and ambiguity rules.

## Distinguishing example and falsifier

Record A has handle `gph_x`, digest `sha256:A`, issuer I, and issue time T. A reporter copies its sentence while the page shows a valid signature and a caveat against current-authority use. Later, a fresh check reports revocation or a review gap while the digest stays `sha256:A`. The citation still identifies bytes issued at T and links to A’s current check. It does not update the article or make the claim current. Opaque evidence references remain unavailable.

A synthetic reader-facing test removes surrounding page content and leaves only the copied citation. It must identify exactly one record version and claim, show issuer and issue time, state the bounded purpose, and provide the verification path. Keep bytes, digest, statuses, and a neighboring claim unchanged as controls. Try record B with A’s handle, a mismatched digest, missing document, transport failure, fresh refusal, and later revoked-key observation. A wrong-record handle or digest must refuse to resolve. A refusal or expired TTL must not reuse the snapshot. Falsify the recommendation if the detached citation cannot preserve identity and limits, or an institutional citation format carries them more simply.

**Pattern pass.** P03, P05, P08, P10, and P13 apply. Producer, signed artifact, verification bridge, whole-record consumer, and export exist. Claim citation is `surface_missing`; its semantic acceptance test is `semantic_test_missing`. Keep it a small projection over admitted data unless deep linking requires a record-bound selector contract.
