# Document editing, preview, and lineage for bureaucratic drafts

*Candidate research note.*

## Decision

Use a staged document canvas with a focused inspector for editing, history, and issues. Keep permanent side-by-side canvas and inspector for later multi-block comparison. The editor exposes only `operator_note.text`, and the renderer uses a 940px reading width. A second pane would compress the document and give source and saved candidate equal visual weight. On stale base, preserve the version and reason in history, then label the canvas as the latest known source-render response with profile and render time. Group each export with its target object.

Pattern pass P03/P04/P05/P10 covers hidden lineage, status dimensions, authority boundaries, and semantic validation. Live preview of unsubmitted text has `bridge_missing` in this path.

## Confirmed path

`policy-engine/apps/runtime-dashboard/src/features/artifacts/route.tsx:43` maps `/artifacts/:artifactId` to `ArtifactInspectorPage`. For decision packets outside candidate view, the page passes `expectedRef` or an ID-only fallback (`policy-engine/apps/runtime-dashboard/src/features/artifacts/routes/ArtifactInspectorPage.tsx:1045-1051`). The route test checks exact profile propagation but mocks `BureaucraticArtifactView` (`policy-engine/apps/runtime-dashboard/src/features/artifacts/routes/ArtifactInspectorPage.test.tsx:139-149,2693-2716`).

`policy-engine/apps/runtime-dashboard/src/features/artifacts/bureaucratic/BureaucraticArtifactView.tsx:45-79,121-138` accepts an `EvidenceArtifactRef` or ID. Saved-draft selection requires jurisdiction `ua`, exact profile, render document, and authenticated reader. `policy-engine/apps/runtime-dashboard/src/api/hooks/useBureaucraticRender.ts:197-300` sends profile, template, language, temporal scope, and `trust_view` in a no-store request, then refuses profile or time mismatches. `trust_view` requests a source-reference appendix. `include_editable_docx` is an export option. There is no generic preview flag. The header shows packet identity, render time, status, profile state, and time semantics (`policy-engine/apps/runtime-dashboard/src/features/artifacts/bureaucratic/renderers/shared/BureaucraticHeader.tsx:16-101`).

`policy-engine/apps/runtime-dashboard/src/features/artifacts/bureaucratic/BureaucraticDraftEditor.tsx:107-165,200-205` gates the hash-bound note edit on exact profile, jurisdiction, role, permission, editable path, and completed non-stale read. Typing changes local state only. The canvas receives a current saved document after readback or save. Draft versions carry refs, changed fields, actor and times, and `rule_version_status: not_established` (`policy-engine/apps/runtime-dashboard/src/api/validators.ts:9090-9119`). The editor shows version and currentness but omits parent, changed-field binding, and rule-version status.

A key risk is an action-to-object mismatch. With a full source selection, top-level HTML, print, CSV, and editable DOCX actions fetch the source rendering (`policy-engine/apps/runtime-dashboard/src/features/artifacts/bureaucratic/BureaucraticArtifactView.tsx:292-331`). Saved-version exports use the selected draft ref (`policy-engine/apps/runtime-dashboard/src/features/artifacts/bureaucratic/BureaucraticDraftEditor.tsx:278-307,493-523`). The canvas can show a saved draft while the top toolbar exports the source, and both HTML actions share a label. Artifact view tests mock draft reads as empty. Editor tests cover saved exports and stale or authority refusals separately, leaving this combination untested (`policy-engine/apps/runtime-dashboard/src/features/artifacts/bureaucratic/BureaucraticArtifactView.test.tsx:36-48`, `policy-engine/apps/runtime-dashboard/src/features/artifacts/bureaucratic/BureaucraticDraftEditor.test.tsx:92-164,244-298,342-390`).

This extends `review-adaptation.md` with the UI consequence that canvas and action need matching identity.

## Research observations

GOV.UK guidance places website preview on the draft, then uses separate `Submit for 2nd eyes`. Reviewers decide whether to publish or reject, and preview links have separate access and expiry rules. This supports distinct render and review states without granting PolicyOS a publishing role. [GOV.UK, Send standard content types for review](https://guidance.publishing.service.gov.uk/publish-update-retire-content/standard-content-types/send-standard-review/)

GitHub separates conversation, commits, checks, and changed files. Draft pull requests cannot merge. GitLab offers inline or side-by-side diffs and selectable prior diff versions. Side-by-side suits many sequential edits, while one field favors staged context. [GitHub, Pull requests](https://docs.github.com/en/pull-requests/reference/pull-requests) · [GitLab, Changes in merge requests](https://docs.gitlab.com/user/project/merge_requests/changes/) · [GitLab, Merge request diff versions](https://docs.gitlab.com/user/project/merge_requests/versions/)

LibreOffice marks edits with author, time, and comments. W3C Web Annotation anchors text with exact text, prefix, and suffix, and recommends state when content changes. Here, issues should bind to source or draft ref, `block_id`, and base digest. [LibreOffice, Recording Changes](https://help.libreoffice.org/latest/en-US/text/shared/guide/redlining_enter.html?DbPAR=WRITER&System=LIN) · [W3C, Web Annotation Data Model](https://www.w3.org/TR/2017/REC-annotation-model-20170223/)

## Proposed interaction

Keep the canvas primary. Its identity row names `Source rendering` or `Draft version N`, then shows artifact/profile, render time, temporal scope, and server currentness when available. Show source currentness, draft currentness, template review, and rule-version status separately. The inspector holds the labeled note field, parent and changed-field refs, and issues anchored to a block and digest.

Inputs are the exact source ref, render request scope, reader permissions, and selected draft ref. Outputs are the source rendering or saved draft with separate export bytes.

While text is unsubmitted, label it as an unsaved change and the canvas as last saved or source rendering. After save, show the returned draft with version-specific HTML or DOCX actions. Label source-render actions separately. If `currentness` is stale, preserve its history and reason, disable edit and saved-draft export, and mark the candidate preview unavailable. A known source-render response can remain visible with its own identity. If profile, jurisdiction, or render response is unavailable, show the reason and keep actions unavailable. Retain the draft watermark and status. Add no approval or publication action.

Use existing named regions and labeled controls. Status stays readable without color. At narrow width, stack the inspector after the canvas while preserving keyboard order and issue anchors. Any transition must honor reduced motion.

## Distinguishing check and falsifier

Semantic integration case: source profile A, saved draft v1 changes the operator note, then profile B returns stale. Check v1 remains in history with its reason but not the candidate canvas, the source response is named, source-export bytes match it, and saved-draft export returns no bytes. Repeat with a current version and keyboard-only navigation at narrow width. This checks target identity and stale refusal beyond a screenshot.

Keep exact profile binding, permission gates, server currentness, and watermark as controls. Reverse the recommendation if a producer creates an exact validated preview from unsubmitted text or several edited blocks need simultaneous issue comparison. A semantic integration test showing the saved-draft canvas and top toolbar bind to the same verified draft ref would falsify the export mismatch. Practical consequence: one readable surface with source rendering, saved candidate, and unavailable preview as distinct states.
