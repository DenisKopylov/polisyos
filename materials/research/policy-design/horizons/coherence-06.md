# Keep a case thread stable while its purpose and actions change

## Decision

Add a small static work context header to existing task pages where the owning producer binds identity. Show the run, case, purpose, and exact edition or branch locator when supplied. Keep the body specific to its task and let each producer determine status and actions. This gives a reviewer a place to reorient without implying that draft, objection, and route error are stages of one lifecycle.

## Bounded paths in this checkout

`policy-engine/apps/runtime-dashboard/src/app/routes/routes.tsx` registers `/runs/:runId/case` with a run paper loader. `policy-engine/apps/runtime-dashboard/src/features/runs/routes/CaseWorkspacePage.tsx::AuthorizedCaseWorkspace` accepts a packet only when the read is neither errored nor paused and its run ID matches the route. It derives `case_id` there. An unavailable packet gets an unavailable card and no acquisition workspace. Its selector compares a selected route with the current list and passes currentness to the approval flow. This anchors that page without establishing shared identity across run pages.

`policy-engine/apps/runtime-dashboard/src/features/runs/components/PolicyRevisionEditor.tsx` is mounted on the run overview. Its local edit lives in React state scoped to session generation, run, tenant, cell, and user. A stale submission can be retained as a server branch and reopened through its artifact ID and profile digest. Historical editions use `policyRevision`.

`policy-engine/apps/runtime-dashboard/src/features/runs/routes/tabs/GovernanceTab.tsx` mounts `DisputeRegistryPanel`. Reviewer notes use browser local storage with a 24-hour envelope bound to tenant, user, and run. A decoded note receives `open`, while governance issues are projected as `under_review`. The panel does not resolve notes or establish an institutional dispute lifecycle. Scoped lookup is not a confidentiality boundary for origin-wide storage.

`policy-engine/apps/runtime-dashboard/src/app/routes/RouteErrorElement.tsx` maps status 0, 401, and 403 to unavailable or access messages, without case or run identity. Status 0 does not establish settled failure. `policy-engine/apps/runtime-dashboard/src/features/runs/routes/RunDetailErrorElement.tsx` has narrow exact branch and historical revision paths. `bridge_missing`, `surface_missing`, and `semantic_test_missing` apply across routes.

Nearest work covers separate seams. `interactions/interruption-00.md` studies focus and authority during a live route interruption. `motion-00.md` distinguishes transient status from settled outcomes. `studio-00.md` studies reflow of one comparison. `edition-00.md` covers exact-base drafts. `reconsider-00.md` holds one case and action set fixed. `synthesis.md` and `followup.md` preserve scope and evidence. This note asks how identity should persist when those independent routes offer different actions.

## Human factors evidence and the choice

Ratwani and Trafton report two experiments. Eye fixations returned near the last location, and a spatial task disrupted resumption. This supports a locator cue, though not policy identity continuity. [Spatial memory guides task resumption, 2008](https://gregtrafton.com/papers/a480059.pdf)

Cane, Cauchard, and Weger directly examined two reading experiments. Highlighting the interrupted word aided resumption after 60 seconds. The reading task supports a location cue. The choice to resume stale policy work remains untested. [The time-course of recovery from interruption during reading, 2012](https://www.interruptions.net/literature/Cane-QJExpPsychol12.pdf#page=1)

Sellen, Kurtenbach, and Buxton studied two text editing mode experiments. Visual feedback reduced errors. A separate experiment found sustained pedal feedback reduced errors compared with latching feedback. Their small vi study does not establish the effect of a policy header. [The prevention of mode errors through sensory feedback, 1992](https://www.billbuxton.com/ModeErrorsHCI.pdf#page=1)

Nicholas and Cohen measured risky-gamble information gathering around an eight-second interruption. Participants partly restarted and needed more time and information, while average outcomes did not worsen. Recovery time misses whether a reviewer reconstructed the basis and action set. [The effect of interruption on the decision-making process, 2016](https://www.cambridge.org/core/journals/judgment-and-decision-making/article/effect-of-interruption-on-the-decisionmaking-process/7E09579FBF2EDEDA04F70919561A2647)

Bargh and colleagues’ fifth experiment offered 62 undergraduates a choice after a word task interruption. A goal prime changed resumption over the more enjoyable cartoon task from 32% to 66%. This result does not predict professional review choices. [The Automated Will, experiment 5](https://pmc.ncbi.nlm.nih.gov/articles/PMC3005626/)

The rival is fresh state salience. A task page may make a changed action set clearer, while a persistent frame may anchor someone to stale work. Compare both with identical current status, purpose, evidence, and action prominence. Ask people to resume, inspect current state, defer, or abandon, then ask why. Score exact case and version recognition, status interpretation, next permitted action, blocked wrong actions, and reacquisition time. Keep the frame static and keyboard reading order intact. During a transient read failure, label currentness unverified and withhold protected actions. Mark an old comparison stale only after a successful fresh read proves its basis changed. Settled failure needs its own producer-backed state and actions.

## Distinguishing replay and pattern pass

Use synthetic run R-17 and case C-2. A reviewer starts a 24-day candidate on edition 4 and receives branch B1 bound to its artifact and profile digest. Another author advances current policy to edition 5 at 26 days. On the bound editor route, temporary status 0 keeps B1 and its purpose visible with currentness unverified and zero protected requests. A fresh read of edition 5 marks the old comparison stale until re-review. Changing only a South sibling policy is the negative control and leaves R-17 and C-2 unchanged. A second viewer in the same browser sees no first reviewer’s local draft or objection and inherits no authority. If the route fails before identity resolves, the generic fallback displays no invented case frame.

P02 and P03 cover the missing bridge and surface. P04, P05, P08, and P09 preserve composed status, purpose, version time, and warning lifecycle. P10, P26, and P38 require comprehension, informed choice, and resolved identity beyond a shared run ID. P13 keeps the first increment small. The replay and human study were not run. Keep task pages if equal-salience trials show fewer wrong actions or better comprehension there. Falsify the frame if it increases stale-action attempts or cross-viewer exposure.
