# Visual case 04 — separate decision posture from record identity at first scan

## Decision

For the authenticated Run Paper report, put the existing decision-relevant fields ahead of record identity and auxiliary status details in one plain-text, headed group. Keep its path/value sidecar as the full status/evidence readout. Do not harmonize these dimensions into a row of status chips. The specific missing link is a typed decision-first presentation over fields the packet already supplies; the current status projection is a generic `path`/`value` list and preserves packet order rather than distinguishing claim posture from identity.

## Observed path

`RunReportPage` first requires `runs.review`, resolves the selected run to its current alias, then reads a typed `RunPaperPacket` through `useRunPaper`. `RunPaperDocument` builds `RunPaperStatusProjection` and renders `RunPaperStatusProjectionView` immediately after the report heading. The view first shows run ID, packet schema, projection hash, projection rule, and intended audiences, followed by raw status and evidence paths. It is neutral, but identity precedes its currentness, validity, and authority-purpose facts. Its useful existing neutral treatment is the labeled path/value readout itself.

`AuthorityBadge` is a separate operator-diagnostic primitive. It accepts a branded presentation created from owner diagnostic DTOs, derives tone from recognized diagnostic states, and keeps `projection_only` or unknown extensions neutral. `OperatorDiagnosticPanel` uses it. The Run Paper report does not. Reusing that badge for arbitrary packet fields would move diagnostic vocabulary into a different contract and make presentation tone do work the typed source must do.

The reachable source path has a meaningful mixed fixture, though no live service was accessed and no deployed record was established. `runPaperPacketFixture` with `availableRunPaperCaseFixture` and `runPaperBasisBindingFixture("limited")` includes an open blocker, an accepted limitation, an open objection, and an open abstention. Its binding is `limited`, `claim_currentness` is `not_established`, the claim-head reference is null, and `may_authorize` remains `false`. The case record’s boundary limits its claim to `governed_case_projection` and lists `production_authority` under `may_not_use_for`. The paired `current` binding still has `may_authorize: false`. The report’s existing controls export the machine packet, export the same status projection as Markdown, or print the report. These are readout actions, not a policy approval path. The current pair is source evidence only; its tests were read and not run.

## Comparators and recommendation

A harmonized chip set could make individual labels quick to pick out. It also risks making unlike dimensions look like one severity scale. GOV.UK defines tags as status indicators, advises against interactive styling, and says more tags make statuses harder to remember. Its component history records that users mistook darker tags for buttons. USWDS similarly warns that tags are often confused with buttons and should not crowd areas containing real buttons. The dashboard composition rule also bars collapsing status dimensions into one pill.

The stronger comparator is explicit hierarchy with words. NHS warning-callout testing reports that users noticed the callout and understood its warning purpose. Its research says specific headings help users find relevant information quickly, including users who cannot distinguish the color. GOV.UK reserves notification banners for information outside the current page task and says users often miss them. Its advice puts directly relevant information in page content. USWDS asks alert headings to name the message type, give next steps when a response is needed, and distinguish advisory `status` from urgent `alert` roles. This is a review readout, so an in-page heading is more fitting than a notification banner. NN/G’s eyetracking study found people ignored content that looked like advertising in banner and right-rail positions; it studied ads rather than policy reviews, so it supports caution about banner-like salience rather than a direct prediction here.

Use one text-led group at the top of the status sidecar: decision validity and review-required state, claim currentness with its evaluated time, and authority purpose, `authoritative_for`, `may_not_use_for`, and `may_authorize`. Keep each value labeled and separate. Put packet identity and version/hash fields in a compact record-details group next. Keep grounding, admission, promotion, and issue-level facts in the complete supporting-facets section. Do not compute an overall severity or reuse color as a grant. Show blocker, limitation, objection, and abstention facts with their actual labels and statuses. Preserve `not_established` explicitly. There is no redundant authority chip on this route to remove; avoid adding a chip that repeats the new text group.

## Distinguishing case and limits

Compare the existing `current` and `limited` basis-binding fixtures while holding run ID, packet version, issue records, and export controls fixed. A reviewer should spot the difference in currentness and binding scope before reading identity details, and should still see `may_authorize: false` in both. Exporting Markdown must retain the same exact values and source references. The access-denied route remains the negative access control and must reveal no packet. Reject this hierarchy if it hides a secondary facet, turns `active` decision validity into a claim-currentness conclusion, or leads reviewers to treat the presentation as approval.

Pattern pass after the second register read: P03 identifies the first-scan surface gap; P04 guards against status collapse; P05 keeps purpose and authority with the typed owner; P08 preserves separate evaluation and evidence times; P10 requires a scan task that tests comprehension; P13 favors one hierarchy over added badge machinery. The target subfeature is `surface_missing` at decision-first prominence and `semantic_test_missing` for authenticated reviewer scan adequacy. The route and typed packet already exist. Human scan adequacy is unmeasured.

## Sources

- [GOV.UK Tag](https://design-system.service.gov.uk/components/tag/) and [Notification banner](https://design-system.service.gov.uk/components/notification-banner/)
- [NHS warning callout and its research summary](https://service-manual.nhs.uk/design-system/components/warning-callout/)
- [USWDS Tag](https://designsystem.digital.gov/components/tag/) and [Alert](https://designsystem.digital.gov/components/alert/)
- [Pernice, Banner Blindness Revisited](https://www.nngroup.com/articles/banner-blindness-old-and-new-findings/)
