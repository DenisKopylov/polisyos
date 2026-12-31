# Bind resumed operator notes to the exact policy packet

## Decision

Keep the existing bureaucratic draft version path for packet-level operator notes. Preserve subject and basis separately from editable, recoverable text. A same-title packet or moved row cannot inherit the note. If the source changes, show prior text as detached and require an explicit copy into a newly reviewed candidate. Copying creates no finding, decision, or publication authority.

## Confirmed local path

In `apps/runtime-dashboard/src/features/artifacts/bureaucratic/BureaucraticDraftEditor.tsx::BureaucraticDraftEditor`, the edit context key includes the full typed `sourceRef`, genre, jurisdiction, template version, language, temporal scope, and trust view. `evidenceArtifactRefKey` includes artifact ID, kind, media type, and manifest profile digest. Unsaved text is used only when its stored context key matches. The parent `BureaucraticArtifactView` also renders a selected draft document only when its captured editor key matches the live editor key.

The server resolves the exact packet profile. `BureaucraticRenderingService.prepare_draft_write` requires an allowed operator, the same source on any parent draft, and a matching `base_sha256`. The API test `test_bureaucratic_draft_is_content_addressed_reopenable_and_exported_from_saved_ast` reopens the exact draft ref, refuses a cross-source read, and rejects a stale base. It checks `operator_filled` and `authority_effect=none`. A UI test preserves text after a decision-currentness conflict. These guards prevent silent packet retargeting and promotion by note alone. No wrong-object failure was established.

The boundary is packet-level. The fixed `operator_note` block is not an annotation on an individual claim or clause. The response binds source ref and hash, template ref, parent draft, and currentness. Its `rule_version_status` is `not_established`, so source integrity is stronger than the visible deliberation record.

## Risk and alternatives

The editor’s history controls say “Draft version N” without repeating source profile or rule status beside the text. This is a legibility risk with same-title packets, not evidence of misbinding. The inspected UI and API tests cover exact source and stale-base behavior, not a same-label pair after reorder. A separate unrun trace is warranted because, after an awaited save, shared `setEditState(null)` and `setStatusMessage` are not context-keyed. If the editor stays mounted through a switch and the new packet is edited before the old save resolves, the late response could clear new unsaved text or show a save cue under the new context. The parent projection remains keyed, so this is not evidence of persisted cross-packet binding.

Copying a note when title or nearby wording matches preserves prose but makes a label stand in for identity. Keep it with the exact packet profile and parent. W3C’s Web Annotation model uses exact text plus prefix and suffix, yet says multiple matches remain multiple; positional selectors are brittle after edits. Hypothesis v1.1772.0 checks a recovered range against the exact quote before fallback, and its matching test rejects an absent quote while allowing a valid quote when position fails. These are within-document safeguards, not proof that similar wording names the same policy object. [W3C Web Annotation Data Model, selectors](https://www.w3.org/TR/annotation-model/#text-quote-selector) · [Hypothesis anchor implementation](https://github.com/hypothesis/client/blob/v1.1772.0/src/annotator/anchoring/html.ts) · [Hypothesis anchor tests](https://github.com/hypothesis/client/blob/v1.1772.0/src/annotator/anchoring/test/html-test.js)

Sellen, Kurtenbach, and Buxton’s two text-editing experiments found salient mode feedback reduced mode errors. This supports visible bound-versus-detached state, not policy-object identity. Trafton et al.’s accessible abstract reports faster resumption after an eight-second warning; it measures return speed, not subject correctness. [Sellen et al., 1992](https://www.billbuxton.com/ModeErrorsHCI.pdf) · [Trafton et al., 2003](https://www.sciencedirect.com/science/article/abs/pii/S1071581903000235)

## Interaction and discriminator

Show a basis row above the note with packet label and stable ID, profile digest, template, period, and rule-version state. Mark it packet-level. Distinguish saved, unsaved, detached, stale, and review-required states. On packet change, keep the old note under its old identity. “Copy text into this candidate” copies only the body; the new packet stays selected and the user reviews before saving. Existing server checks still gate writing and export.

Use two packets titled “Evening clinic route.” A has profile A, 2027 scope, and “Hold expansion until return-trip access is checked.” B has another profile, 2028 scope, and a changed basis. After reordering and opening B, A’s note stays with A and B shows its own state. Hold A’s save response, switch to B, type a note, then release A’s response. B’s text must survive and the save cue must remain tied to A. A recovery panel can expose A’s text with source and date; copying into B creates only a candidate. Negative control: reorder display rows while ref, profile, and basis stay identical. The selected draft and text remain unchanged.

For keyboard and screen-reader users, include stable ID and period in each same-label row, expose basis as text, and keep save/export unavailable for stale or unresolved versions. No animation is needed. Inspect selected ref, saved payload, rendered text, and accessible tree. Replay proposed, not run. Falsify the recommendation if current UI already exposes these distinctions and passes the divergent-packet case.

## Pattern pass

P04/P05 preserve mixed currentness and the candidate-to-authority boundary. P07/P08 keep rule and temporal basis explicit. P10/P32/P33/P38 require semantic identity, resolved refs, and a same-label adversarial case. Packet guard exists. Claim-level subject is `artifact_missing`; rule-version verification is `verification_missing`; visible basis is `surface_missing`; divergent replay is `semantic_test_missing`. Reuse the existing owner unless claim-level subjects need a producer and consumer. Acceptance means A’s note cannot appear under B by title, row position, or passage match, while deliberate recovery leaves B’s authority unchanged.

This case is narrower than the prior cross-team resume work in `interactions/studio-03.md` and `horizons/navigating-01.md`: it concerns object and revision binding inside the bureaucratic note editor.
