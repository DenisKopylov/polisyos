# Keep a Return Intention With the Draft It Resumes

## Decision and boundary

Extend the existing personal Composer draft with one optional sentence in the author’s own words about the first action they plan to take on return. Bind it to that author, the saved draft and its relevant input revision. It is a candidate reminder and grants no authority.

Nearby notes cover other units. `../interactions/interruption-00.md` examines focus and action eligibility during an interrupted read. `../interactions/hiddenwork-02.md` reads back an agent job for another operator. `reread-02.md` concerns a new reviewer taking a question, while `../followup.md` treats retrying an operation after an uncertain result. This note concerns the same author’s own next action.

## Confirmed Dashboard path

`ComposerDraftRecord` in `policy-engine/apps/runtime-dashboard/src/features/composer/state/composerDraftRepository.ts` stores mode, run origin, form values, `updatedAt`, and an optional exact `problemFramingSelection` pointer with frame-scope and revision-profile refs. A strict schema rejects other fields. The IndexedDB repository uses verified tenant and user scope and a 24-hour TTL. Reads distinguish found, missing and unavailable. This is device-local.

`useComposerDraftPersistence` in `policy-engine/apps/runtime-dashboard/src/features/composer/routes/ComposerModeSections.tsx` hydrates and debounces edits. `DraftNotice` reports a restored draft and its save time, with a discard action. `policy-engine/apps/runtime-dashboard/e2e/journeys/ux02-shell-draft-discovery.spec.ts::finds a saved Composer draft and opens visible keyboard help` fills a brief, leaves Composer, finds the saved item in the command palette and reopens it without a run-creation POST. This proves form recovery. I found no field or consumer for the author’s next intended action or a target-specific stale state.

## Research and inference

The publisher abstract of Leroy and Glomb’s four-study paper reports that a brief return plan mitigated attention residue and protected performance on the interrupting task. That supports attention release, not a persistent same-author return surface or version-bound intention ([Leroy and Glomb, *Organization Science*](https://doi.org/10.1287/orsc.2017.1184)).

Trafton and colleagues’ full paper has 17 volunteer NRL employees using two simulated tasks. An 8-second warning enabled more preparation, measured through think-aloud reports, and shorter resumption lag in the first session. Immediate-interruption participants caught up over three sessions. This supports a brief opportunity to encode a next action and cue. Its small workplace sample and simulated tasks limit transfer to policy review ([Trafton et al., *International Journal of Human-Computer Studies*](https://doi.org/10.1016/S1071-5819(03)00023-5)).

Dodhia and Dismukes’ publisher abstract reports two experiments manipulating intention encoding and retrieval. It treats resumption as prospective memory and identifies abrupt diversion and indistinct return cues as risks, without evidence about software persistence or authority ([Dodhia and Dismukes, *Applied Cognitive Psychology*](https://doi.org/10.1002/acp.1441)). Adler and Benbunan-Fich used six predefined tasks. Negative feelings triggered more self-interruptions, and more switches reduced accuracy. Katidioti and colleagues’ two experiments included 28 behavioral and 21 pupil-measurement participants. Self-interruptions added about a second to total task time but did not change resumption lag. These closed laboratory tasks do not establish policy-review outcomes and caution against mandatory prompts ([Adler and Benbunan-Fich](https://doi.org/10.1016/j.chb.2013.01.040), [Katidioti et al.](https://doi.org/10.1016/j.chb.2016.06.037)).

## Proposed alternative and interaction

One option is today’s automatic form restore, which preserves fields but leaves the next action implicit. Another is a separate task or handoff record with a new owner and lifecycle. Prefer a small extension of the existing private draft.

Before a voluntary pause, the author may enter “Next on return” and choose “Pause and save.” After an unexpected interruption, the same author can add a sentence on return if none was saved. A return card shows the sentence, author and target. “Go to target” focuses or scrolls to that Composer section. “Edit plan” and “Clear” change only the local draft. The card never launches a run. Render four local states outside run status: no plan, saved, stale target and unavailable. Use a text-only card. Keyboard focus moves only after “Go to target,” and reduced motion changes nothing.

Bind the intention to the existing tenant/user scope and draft key, a stable section or field identity, and a content-bound revision of relevant inputs. Preserve exact frame or artifact refs already present. If the target revision changes, retain the old wording as historical and ask the author to review or edit it. If the record expires, scope is unverified or IndexedDB cannot be read, report unavailable. A blank or unavailable plan says nothing about task completion or authority. An abrupt pause cannot create an intention the author had no chance to write.

## Semantic replay and pattern pass

In a synthetic replay, user U in tenant T opens `nl:new` against E14 v5 and records “Check group B’s denominator against E14 v5 before comparing.” E14 advances to v6 while U is away. On return, the card marks the target stale and offers review or edit. “Go to target” may navigate to the source field. Protected run POSTs remain zero until U deliberately launches and the current server gate accepts the input. If local read fails, show unavailable. A negative control reloads unchanged draft values and source revision. It must preserve the intention and make no POST. Measure first correct target, missed or wrong target, stale-revision recognition, time to correct action, duplicate launches and accidental submissions. This replay was not run, and no human study was conducted.

Relevant patterns are P04 status composition, P05 authority boundary, P08 time roles, P09 stale-warning lifecycle, P10 semantic adequacy, P13 proportionality and P26 human-decision integrity. The return-intention capability is `producer_missing` because the current producer writes no intention field, leaving no persisted intent to consume. Falsify the proposal if current restoration produces the same first correct action without stale-target errors, or if the new field increases wrong-target or unintended-launch errors.
