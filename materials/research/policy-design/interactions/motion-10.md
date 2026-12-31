# Keep the exact signed record visible during a same-record refresh

*Candidate research.*

## Decision

For deliberate “Refresh verification” on a `gpr_` route, retain the last successfully admitted record while that same immutable record is checked again. Keep its claims and reading position, but announce that current verification is pending and label the signature-window observation as the last one received. Do not imply current policy authority. Clear the pin immediately on route change or explicit verifier refusal. This concerns an already open record, not initial navigation or background polling.

Retention after failure needs a typed result. Only a positively identified `fetch` rejection before any `Response` arrives, with the request not aborted, may mean “transport unavailable” and keep the prior snapshot. HTTP non-2xx, parse/schema failure, ID mismatch, unknown key and explicit refusal must clear it. The current broad catch cannot distinguish those cases. The old parsed body may remain pinned during the request, but a completed response updates status only if ID, digest, promoted record, schema and document contents still match.

## Confirmed path and gap

`PublicDecisionViewerPage` stores `{recordId, read, response}` and requires both route ID and read generation to match. Manual refresh therefore hides the same-ID record behind loading. Route changes abort and ignore late responses, covered by `PublicDecisionViewerPage.governed.test.tsx::removes a governed record on navigation and ignores its late readback`.

The reader separates signature review, key status and download. `SignatureReview` shows review status, coverage, custody disposition and server `observed_at`. A verified ordinary governed record with a revoked key keeps historical text and shows a caveat, but has no download. Download appears only for a trusted key and hashes the returned bytes against the digest. Signed claim `publishability` remains historical content; `current_authority` is `not_established`. The v2 `local_data_only` profile is stricter: the parser requires a trusted key, so revoked, refused or changed scope removes its source and document.

The mounted successful-refresh test changes `signature_window` to `review_due`, `gap` and `review_required` while preserving the same document; another removes local source and download after refusal. Neither covers pending or a same-ID fetch rejection. The parser does not hash inline JSON against `public_document_digest`, though `fetchVerifiedPublicDocument` hashes downloaded bytes.

## Alternatives and interaction

Whole-page replacement is clear and fail-closed, but removes signed history while a request may only be checking custody. Keep it for HTTP failure, explicit invalid or unestablished authentication, malformed response, unknown or untrusted key, mismatch, and changed digest or body. On the typed no-response transport failure, keep the old parsed record with “latest check unavailable” and the browser-local time the last accepted response arrived. This local receipt time differs from issuer `issued_at` and server `observed_at`.

A CSS View Transition cross-fade cannot stand in for retention. The [W3C specification, §4.2](https://www.w3.org/TR/css-view-transitions-1/#view-transition-painting-order) paints captured old pixels above the document. During animation, captured DOM skips hit-testing while assistive-technology access remains unchanged; the transition tree is not in the accessibility tree. Focus or speech can track the new DOM under old pixels. [React Router’s implementation guide](https://github.com/remix-run/react-router/blob/main/docs/how-to/view-transitions.md) uses an outlet cross-fade for navigation, not verification. This dashboard has no native View Transition call or CSS transition name. Keep refresh static and honor reduced-motion if motion is later added.

[Heer and Robertson](https://idl.uw.edu/papers/animated-transitions) found graphical-perception gains in two controlled chart experiments, not for reading signed records. Announce pending and final states in a concise atomic `role="status"` region, as described by the [WAI status-message technique](https://www.w3.org/WAI/WCAG21/Techniques/aria/ARIA22). Keep keyboard focus on refresh and do not jump to the top.

While checking, keep the old ID, digest and body in place with “last verified snapshot; current check pending.” Mark review-window data as the previous observation and suppress download until a fresh accepted response reports a trusted key. On a same-document verified response, update review status in place. An ordinary record with a verified revoked key may keep historical text under its caveat without download. Preserve the parser’s refusal for revoked local-data-only records. On changed identity or explicit refusal, remove the body, local source and download immediately. A different route ID clears the pin before requesting the new record.

[Crossref’s Crossmark guidance](https://support.crossref.org/hc/en-us/articles/115000501246-Crossmark-registering-updates) recommends linked correction and retraction notices because in-place edits obscure the record. This supports identity preservation, not a PolicyOS successor relation or currentness.

## Distinguishing experiment and pattern pass

Use synthetic v2 record A with one claim, trusted key, complete monitored coverage and a known digest. Hold the refresh response open. Keep the claim, digest and scroll position visible; announce pending while focus stays on refresh. Return the same document with `review_due`, `gap` and `review_required`. Preserve the body, update observation, and keep `current_authority` unestablished. A typed no-response rejection preserves the labeled snapshot and suppresses download. HTTP denial, parse failure, changed body/digest or unestablished response clears it. A revoked ordinary record may retain historical text without download; a revoked local-only record stays refused. Control: navigate A to B, then resolve A late; A must not reappear. Inspect DOM and accessibility tree by keyboard, not screenshot alone.

Relevant patterns are P03, P04, P05, P08, P09, P10, P32 and P38. Producer, typed response and consumer exist. The gap is `semantic_test_missing` for pending and transport-failure behavior. Keep review-window, key and publication states separate. Falsify this recommendation if the old inline body cannot be attributed to the prior server-admitted record, or if a same-ID refresh must remove all access to historical bytes. First minimal step: a same-route pinned snapshot, a typed transport result, a visible status and the negative/control test above; no backend transition model is implied.
