# Test whether novice designers retain a reusable composition pattern

**Decision.** Should a novice composing a policy candidate see a complete answer before a first attempt? Keep an editable reference available, but put a brief, reversible attempt before its reveal in a learning surface. Do not make the attempt a condition of operational review or publication. Scope is composition retention, separate from cases 04 and 02.

## What the studies establish

Bastani et al. randomized classes at one Turkish high school across four 90-minute math sessions. GPT Base raised assisted practice scores, then lowered unassisted exam scores by 0.054 on a 0–1 scale, 17% below control. GPT Tutor's unassisted score was indistinguishable from control. Its prompt supplied teacher-authored hints, solutions and misconception guidance while asking it not to give direct answers. I read the corrected PNAS design, Table 1, interaction analysis and limitations. The treatments also differed in teacher knowledge and feedback, so they do not isolate answer visibility. Outcomes were short-term and site-specific. [Bastani et al., PNAS](https://doi.org/10.1073/pnas.2422633122)

Noy and Zhang's randomized writing study measured time and blinded quality. The published Science abstract reports 40% less time and 18% higher quality. Its two-month follow-up measured self-reported use, not unaided skill. I read the abstract and MIT working-paper methods. [Published article](https://doi.org/10.1126/science.adh2586) · [MIT working paper](https://economics.mit.edu/sites/default/files/inline-files/Noy_Zhang_1.pdf)

Kestin et al.'s Harvard physics crossover found higher immediate post-test scores after a scaffolded AI tutor than after in-class active learning. It did not compare answer reveal or test delayed unaided composition. I read its design and limits. [Scientific Reports](https://doi.org/10.1038/s41598-025-97652-6)

Kapur randomized ninth-grade math students in two studies. Generating solutions before instruction improved conceptual understanding and transfer over instruction first. Peer worked-solution evaluation fell between those conditions in study two. I read the designs and scoring. One school and immediate tests limit transfer to policy work. [Cognitive Science](https://doi.org/10.1111/cogs.12107)

## Current path and boundary

`ProblemFraming.tsx::FrameCard` labels generated frames as candidates and shows source, outcome, target, constraints, time and evidence needs, with select and confirm/launch actions. `PolicyRevisionEditor.tsx` edits a scoped candidate, previews **Review change**, then offers **Confirm revision** or **Decline change**. Component and accessibility tests check predecessor readback, historical restriction and keyboard return to current. `PolicyRevisionService.preview` persists an exact diff bound to the current edition. `confirm` advances a `local_candidate_design`. Sources are `policy-engine/apps/runtime-dashboard/src/features/{problemFraming/components/ProblemFraming.tsx,runs/components/PolicyRevisionEditor.tsx}` and `policy-engine/src/polisyos/runtime/http/services/control/policy_revision.py`.

These paths have no learning artifact or consumer linking answer exposure to an unaided second-case response. That link is `absent/unallocated` here. The revision capability is present.

## Minimal offline witness

Keep these exact inputs and traces as inert fixtures. Both cases have ten consented bookings and SMS capacity for ten. `C1` has reachability for all ten in `RC-10/v1`. Its reference is `operator=SMS 24h reminder; target=10 verified consenting bookings; direct effect=message delivered; intended effect=reduce missed appointments; status=candidate; effect claim=none`.

`C2` changes reachability evidence only. `RC-7/v2` verifies seven of ten. Reachability for the other three is the sole unsupported decisive input. Exact unaided response: `target=7; source=RC-7/v2; unknown=3; direct=message delivered; intent=reduce missed appointments; status=limited; next=request RC-3; effect=none`. `RC-3` is the requested current roster for those three. Score 0–4 for bounded target, source and unknown, direct/intent separation, and limited status with a resolving action.

| Archived trace | C1 event | Exact C2 response | Score |
| --- | --- | --- | --- |
| `reveal-copy` | Open full reference | `target=10; status=publishable; source=RC-10/v1` | 0/4 |
| `reveal-correct` | Open full reference | Exact unaided response above | 4/4 |
| `scaffold-correct` | Open prompts only | Same response, no answer exposed | 4/4 |

`reveal-correct` counters treating answer exposure as proof of failed learning. One trace cannot identify an effect. Renaming C2's district label is a negative control and must leave the score unchanged. Removing `RC-7/v2` must make the result unavailable, or the scorer ignores provenance. This tests scoring logic only. It was not run and measures no human learning.

## Interaction and identification

For a future authorized comparison, keep case facts, fields, links, time allowance and **Inspect source**, **Edit candidate**, **Preview**, **Keep draft** and **Decline** controls identical. One guide panel contains the full composition; the other contains the same prompts and evidence without a completed answer. Keep PolicyRevision preview and candidate status unchanged. Store study traces separately. Score assisted first-case quality, unaided second-case joint admissibility, time and unsupported overclaim separately. Use fixed case bytes, a held-out second case, predeclared rubric and blind assessors to reduce rival explanations from feedback, difficulty, prior skill and interface friction. No recruitment or human study is proposed.

Make the guide a keyboard-operable disclosure. Announce its open state without streaming the answer as a live region. Preserve focus and source links. Reduced motion uses static expansion. Check screen-reader and keyboard transitions plus source and preview actions beyond a screenshot. Missing, stale or unavailable `RC-7/v2` keeps the candidate limited and explains the blocker. A learning score or LLM composition cannot gain authority. The decision owner retains the existing review and institutional signature boundary.

**Pattern pass.** P04/P10 require semantic scoring. P05/P15 keep candidates out of authority. P13 favors the offline witness over a new gate. Falsify the recommendation if answer reveal yields equal or better delayed unaided joint decisions without more unsupported claims, or source removal does not change the score. Keep the existing path if its preview supplies the needed information with less burden.
