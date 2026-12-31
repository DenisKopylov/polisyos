# Keep jurisdiction branches recoverable without reviving stale answers

**Decision.** Preserve author-entered text by draft branch. When a jurisdiction changes, remove the old branch’s answers from the active request while retaining them with their exact basis for review. On return, show the saved branch and check its current basis before restoring any answer. A local undo can restore the selected branch name, but it cannot make an old scope or answer current.

## Confirmed local path

`LaunchRunPage.tsx::NaturalLanguageComposerSection` owns the NL form. `forms.ts::naturalLanguageLaunchSchema` has a free-text `nlRequest`, `domainHint`, and data references, with no typed jurisdiction selector. `ProblemFraming.tsx::formatTimeScope` displays a frame’s `jurisdiction_time.region` and policy, data, valid, and as-of times. These are model-produced candidate-frame contents, not a jurisdiction authority record.

The local draft owner in `composerDraftRepository.ts::ComposerDraftRecord` stores form values and optional `problemFramingSelection`. `AuthorityLocalScope` is `{tenantId,userId}`: identity scope, not policy jurisdiction. The frame pointer carries case, frame, scope digest, and exact revision profile.

When `nlRequest` changes, `ComposerModeSections.tsx` clears the selection pointer and calls `useProblemFraming.invalidateDraft`. The hook keeps the prior readback for comparison; an exact question return can reopen it unaccepted. `restore` reads the pinned artifact/profile without cache and verifies actor, tenant, cell, case, frame, and scope digest. `confirmFrame` is explicit. This verifies the saved reference, but does not compare it with a newer jurisdiction basis.

Two route tests establish useful controls. `LaunchRunPage.test.tsx` verifies a changed question drops the saved frame binding; “does not silently restore a measured choice after its question changes and reverts” protects against accidental reuse. A separate open two-district fixture restores a saved priority and explicit unknowns, showing draft resumption without jurisdiction-answer recovery. The narrower gap is branch-keyed recovery for local text, branch answer values, and current scope.

Prior work covers resumable framing and exact-context return in [studio-01.md](../interactions/studio-01.md), [studio-03.md](../interactions/studio-03.md), scoped continuity in `../interactions/continuity-00.md`, and revision-bound editing in [edition-01.md](edition-01.md). `followup.md` proposes local differences beneath common scope. The open link is keeping recoverable wording, active answers, and authority-bearing scope distinct together.

## SurveyJS scout and alternatives

I read SurveyJS v1.12.49 `SurveyModel.clearInvisibleQuestionValues` and `Question.clearValueIfInvisible`. The latter resolves a per-question `clearIfInvisible` against the survey setting and clears when the question or parent becomes invisible. The survey’s completion pass separately clears invisible values. [SurveyModel source](https://github.com/surveyjs/survey-library/blob/v1.12.49/packages/survey-core/src/survey.ts#L6671-L6698) · [Question source](https://github.com/surveyjs/survey-library/blob/v1.12.49/packages/survey-core/src/question.ts#L1700-L1744)

SurveyJS documents `onHidden` clearing at the visibility transition and `none` retaining hidden values. Its cascade example confirms cleared answers do not reappear when a question returns. These modes do not provide branch history. [Survey data model](https://surveyjs.io/form-library/documentation/api-reference/survey-data-model#clearInvisibleValues) · [Simplify Cascade Conditions](https://surveyjs.io/form-library/examples/conditional-logic-and-branching-in-surveys/documentation)

Destructive clearing protects active results but loses branch work. Silent carry-forward preserves values but can leak an out-of-scope answer into results or downstream visibility. A small saved-branch record in the existing draft path is proportionate. SurveyJS v1.12.49 release notes document an `onHiddenContainer` programmatic-load clearing fix, so verify the selected version and load path. [v1.12.49 release notes](https://surveyjs.io/stay-updated/release-notes/v1.12.49)

## Sequence and interaction

Use a fictional cooling-room brief. In North, basis `N-12` says two municipal rooms are staffed through 17:00. The author’s shared text says evening access is unclear, and the North branch contains a candidate answer citing `N-12`. The author switches to South, whose `S-5` record shows different hours and sites. South answers are now active. North’s text and answer remain visible in a saved-branch summary and are excluded from South’s request. If North’s source advances to `N-13` before the author returns, the prior answer is marked stale and cannot enter the active answer set. If the current source cannot be read, currentness is `unavailable`, not unchanged.

Keep current scope and basis near the title. On A→B, announce “South selected. North draft saved from N-12 and excluded from current answers.” “Undo scope change” returns the selector to North but leaves the answer review-only. On return show “Saved North branch · N-12 · current basis N-13” with **Review saved branch**, **Re-answer for current basis**, and **Keep text only**. Review shows saved text, answer, and current basis together. An identical current basis permits re-inclusion only after confirmation. A stale or unavailable basis requires a new answer or visible limitation.

Use polite `role="status"` announcements; keep focus on the selector after switching and on the review button when it opens. Do not shift focus on content change. The transition must work without animation; suppress optional motion under `prefers-reduced-motion`. W3C supports status announcements without focus theft and honoring reduced motion. [Status Messages](https://www.w3.org/WAI/WCAG22/Understanding/status-messages.html) · [Focus Order](https://www.w3.org/WAI/WCAG22/Understanding/focus-order.html) · [Reduced-motion technique C39](https://www.w3.org/WAI/WCAG22/Techniques/css/C39.html)

## Distinguishing replay and pattern pass

Replay North `N-12` → South `S-5` → North after basis `N-13`. Shared text survives, only South values are active in South, and the old North answer stays review-only. Test unavailable current source separately with the same exclusion. An unchanged `N-12` basis can allow re-inclusion after confirmation. A South-only update is the negative control and must not alter North. Keep the measured-choice test unchanged. Replay not run.

Relevant patterns: P04, P05, P07, P08, P10, P13, P15. Capability gaps: `producer_missing`, `artifact_missing`, `bridge_missing`, `consumer_missing`, `verification_missing`, `surface_missing`, and `semantic_test_missing`. Institutions supply or validate jurisdiction and rules. PolicyOS can preserve a candidate branch and evidence link; recovery grants no legal scope or publication authority. Falsify this if the consumer already keys answers to exact jurisdiction/basis and proves stale and unavailable A→B→A handling, or if branch recovery cannot change a decision.
