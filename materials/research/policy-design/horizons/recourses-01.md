# Separate evidence correction from a signed scope request

*Candidate research. No promotion claim.*

## Decision

Should a public reader distinguish a place inside a signed claim boundary with missing or stale evidence from a place explicitly outside that boundary? Recommend two claim-bound actions. New evidence can prompt review of an included claim. Only an issuer-authorized successor edition can change its signed scope.

## Confirmed checkout path

`MonographLayout.buildDecisionPacketDocument` renders missing evidence and critical source gaps without binding them to place/scope or a route. `PublicDecisionViewerPage` fetches exact `gpr_` records; `GovernedPublicRecordView` renders digest, issuer/time, signature, use limits, and claim support, publishability, and readiness. Neither provides correction actions. `GovernedPublicRecordOwner.verify` authenticates history, while `issue` needs a configured signer and mandate bound to packet and owner scope.

`PublicCounterexampleOwner.submit_appointed` admits one bounded numeric challenge for an appointed participant against an exact record digest. That adjacent intake has an API; its dashboard action is `surface_missing`. Its scientific statuses and `local_appeal_route_only` lookup do not receive source corrections or change scope. `decision_basis_reissue.py::_native_reissue` carries affected and unaffected claim IDs internally. The general source-correction and scope-request chain is absent/unallocated: there is no accountable route binding or public intake artifact here.

## Prior work and public-record contrast

[Publicdesk](publicdesk-00.md) and [the kiosk case](publicdesk-01.md) preserve exact editions. [Edition](edition-00.md) concerns author edits; [Reconsider](reconsider-00.md) concerns reviewer judgment. Public contestability (`../interactions/meaning-06.md`) separates scientific challenge, publisher correction, and formal appeal. Old-locator correction (`../interactions/frontiers-03.md`) asks for a verified successor relation. This case isolates whether the place belongs to the signed claim and who can act on that answer.

FEMA is a limited example. Under the [2025 edition of 44 CFR Part 70](https://www.govinfo.gov/content/pkg/CFR-2025-title44-vol1/xhtml/CFR-2025-title44-vol1-part70.html), a property owner or lessee can submit technical evidence about a parcel believed inadvertently mapped inside a hazard area. Within 60 days, FEMA may affirm the zone, issue a Letter of Map Amendment naming the community, map, and property, make no map change, or take more time. The letter goes to the applicant and map repositories. Part 70 is narrow and excludes changed-topography cases. [FEMA’s Online LOMC tutorial](https://www.fema.gov/sites/default/files/2020-07/online-letter-map-change-tutorial-amendments.pdf) describes supporting material and status checking. Broader effective-map changes under [44 CFR §65.4](https://www.govinfo.gov/content/pkg/CFR-2025-title44-vol1/xhtml/CFR-2025-title44-vol1-sec65-4.html) require a written community CEO/designee request; [§65.9](https://www.govinfo.gov/content/pkg/CFR-2025-title44-vol1/xhtml/CFR-2025-title44-vol1-sec65-9.html) allows no change, LOMR/revised map, deferral, more time, or more data. FEMA’s [September 2025 guide](https://www.fema.gov/sites/default/files/documents/fema_r6_risk-communications-guidebook-local-officials_092025.pdf) routes preliminary-map appeals/comments through the CEO. [Map Service Center training](https://emilms.fema.gov/is_0273/groups/259.html) shows panel number and effective date.

## Proposed interaction and boundary

Bind actions to record ID/digest, claim, signed scope, place, evidence version/time, route owner, jurisdiction, deadline, and route-check time. For an included place, show `partial`, `stale`, or `unavailable` evidence. Offer **Send evidence to [source custodian]** only for a verified institution-supplied route. Keep submissions as candidates; show receipt or disposition only when supplied by the responsible owner. PolicyOS may then consume admitted evidence and review the affected claim.

For an explicitly excluded place, show **Outside this claim’s signed scope in edition A** and, if verified, **Request scope review from [issuer]**. A receipt records delivery only. Keep the request pending until the institution supplies a disposition. A signed successor with a verified relation to A is independent proof of changed scope; a request receipt does not establish it. Formal appeal adjudication stays with the institution; PolicyOS can expose verified route and receipt evidence.

Keep the signed boundary separate from evidence denominators. Ten stale or absent records in a named 100-place in-scope denominator are coverage gaps, not ten scope exclusions. Conversely, an excluded place has no denominator for this claim. Use text labels before actions, keyboard-accessible links, and status announcements without moving focus; motion adds no needed information.

## Distinguishing replay

Use synthetic A (`hA`), claim C1 scoped to North and South, with East explicitly excluded. North’s complete denominator is 100 sites: 80 current, 10 stale, 10 unavailable. South has 100 current; East has no C1 denominator. On North’s partial/stale view, evidence correction is the only eligible CTA; a candidate item may prompt North review while A’s scope and South stay unchanged. East gets a scope-request CTA only if an issuer route is verified; otherwise show `route unavailable` and offer copying details. Complete East evidence alone leaves A unchanged. A signed B with verified relation to A can report expansion even if no request receipt exists.

The rival is one generic **Contest this claim** form. Replay partial, stale, and cross-scope inputs through both designs; inspect CTA, recipient, receipt, and affected claim set. Pass if North evidence reaches only its source owner, East scope requests reach only the issuer, and South remains unchanged. Falsify the extension if either CTA routes to the wrong authority or a new East item silently expands A. This replay is proposed; no product test was run.

**Pattern pass.** P03, P04, P05, P07/P08, P10, P32, P35, and P37 apply to public projection, mixed status, signed authority, exact edition/time, semantic coverage, resolved evidence, complete denominator, and scope-predicate provenance. This note proposes route projection only. It grants no authority to accept evidence, expand scope, or decide an appeal.
