# Recheck a public decision record when the viewer returns

*Candidate research.*

## Decision

Recheck after a confirmed BFCache restore, a hidden-to-visible return, or Chromium's document `resume` event. Coalesce overlapping events. Lock download as soon as a return signal fires. Mask local-data-only inline and source content while current trust and disclosure interval are unknown. On `visibilitychange:hidden` or `pagehide` with `persisted=true`, keep that mask in the BFCache snapshot. Ordinary governed records can remain readable as historical snapshots where their profile permits. Current authority stays `not_established`.

Classify pre-response transport failure separately from HTTP, schema, identity, and explicit refusal. A transport failure yields “latest check unavailable” and establishes neither revocation nor offline status. Keep ordinary history per profile and mask local-data-only content until a fresh trusted response re-establishes its interval. No clipboard action exists.

## Confirmed path and missing link

`PublicDecisionViewerPage` in `policy-engine/apps/runtime-dashboard/src/features/runs/routes/PublicDecisionViewerPage.tsx` reads by route ID and local read generation. It has a manual refresh button but no lifecycle handler. Manual refresh hides the record. Fetch rejection collapses offline loss and denial into generic unavailable. [motion-10.md](motion-10.md) covers that path. Focus is return without remount.

`RunDetailLayout` handles `pageshow` only to reschedule scroll and does not inspect `persisted`. `NetworkStatusProvider` tracks visibility and `navigator.onLine`. `RunsLiveProvider` reconnects its stream on visible return. Neither rechecks this public record.

The verification client sends `cache: "no-store"`, `credentials: "omit"`, and `redirect: "error"`. Server route `verify_public_decision_record` returns `Cache-Control: no-store`. The download control appears only for a trusted key. Its click makes a fresh request and hashes bytes against the displayed digest. Server `verified_public_document` rechecks trust and digest and withholds bytes when either fails.

Historical issuance and current key trust are distinct. An ordinary governed record can show authenticated historical text after key revocation with a caveat and no download. The local-data-only v2 parser refuses a revoked key. Its owner also checks current expiry, signing-key and mandate-key revocation, and verifier epoch before returning local data. Neither path establishes current policy authority. The public route is anonymous, so revocation here concerns key status rather than a user role.

## Trigger and cache boundary

The HTML Standard defines `pageshow.persisted` as true when a restored history entry may reuse its previous document. It is the strongest direct BFCache signal. Chromium documents `resume` for frozen pages and a following `pageshow`. `visibilitychange` reports visibility only. It also fires for ordinary tab switches, app backgrounding, and screen locking. Use visible return as a broad freshness trigger. It does not identify BFCache. [HTML Standard, PageTransitionEvent.persisted](https://html.spec.whatwg.org/multipage/nav-history-apis.html#the-persisted-attribute), [Chrome Page Lifecycle API](https://developer.chrome.com/docs/web-platform/page-lifecycle-api).

The API's `no-store` response does not establish the SPA document's main-resource headers. RFC 9111 defines `no-store` for caches. Chrome completed a 2025 rollout that permits some main documents with `Cache-Control: no-store` into BFCache, subject to privacy and API conditions. WebKit source has a no-store bypass under a site-specific quirk. Browser version and actual HTML headers matter. The API directive cannot gate cross-browser freshness. [RFC 9111 §5.2.2.5](https://datatracker.ietf.org/doc/html/rfc9111#section-5.2.2.5), [Chrome no-store BFCache rollout](https://developer.chrome.com/docs/web-platform/bfcache-ccns), [WebKit Quirks.cpp](https://github.com/WebKit/WebKit/blob/main/Source/WebCore/page/Quirks.cpp#L476-L493).

## Proposed interaction and replay

Show `last verified snapshot · check pending`, a fresh trusted or revoked result, or `latest check unavailable` as visible text. Put `role="status"` above the record. Label browser receipt time separately from issuer `issued_at` and signature-window `observed_at`. Do not animate or move focus. Preserve scroll and keyboard focus. Keep a stable status node if revoked verification removes local-only content. The online indicator can guide retry, but cannot establish route availability. A handler-level pending ref blocks download before React commits a disabled state. A return fetch cannot be guaranteed before first restored pixels. If local-data-only disclosure must not flash, the page must already be masked as it becomes hidden or enters BFCache.

Replay a trusted record after server-side key revocation with the new response held open. Download must already be locked. Then return the same historically valid record with `report_key_status=revoked`: ordinary history may remain with its caveat, while local-only source and download stay refused. Repeat offline and keep local-only content masked without calling the key revoked. Fire `resume`, `pageshow.persisted`, and visible return together and count one verification.

There is a second route identity risk to replay. The route is `public/decisions/:signedId`, while state is keyed by record ID and read generation. Resolve A, navigate to B with its response held, then return to A. Route changes do not increment read generation, so old A can match the current ID on the first render. This is a source-derived risk, not a runtime-confirmed failure. The current A-to-B navigation test starts with A's request unresolved. Confirm old A stays historical and cannot unlock download until the new A read resolves.

Control: a fresh initial `pageshow.persisted=false` and the current A-to-B late-response scenario should add no duplicate reads or restore old content as current. Inspect request count and headers, DOM, keyboard focus, and accessibility tree, not just a screenshot. No product tests were run.

Pattern pass: P04 and P08 keep status and time roles distinct. P05 limits projection authority. P09 gives stale warnings a lifecycle. P10 and P33 require semantic and adversarial coverage. P32 protects server admission. P38 rejects visibility as a proxy for BFCache. Producer and download guard exist. The return-event bridge and semantic test remain `bridge_missing` and `semantic_test_missing`. Falsify the recommendation if another canonical consumer already rechecks on resume, or the server returns bytes after observing key revocation. Previously saved, copied, printed, or otherwise captured bytes cannot be withdrawn. The harmless control is historical reading for profiles that permit it, with no new download after revocation.
