# Reveal policy examples after the first authored mark

## Decision

Test a deliberate reveal after the first saved mark against an immediate reveal using the same candidate gallery. Favor delayed reveal as a hypothesis for /compose, then keep it only if it improves the analyst’s first mark without increasing unsupported claims or friction. The inspected route’s first mark is a policy brief. Test any separate sketching flow directly.

## Confirmed first-use path

LaunchRunPage::LaunchRunPage defaults an unparameterized /compose to natural-language mode. NaturalLanguageComposerSection uses buildNaturalLanguageDefaults. The brief, operator intent and evidence references start empty. Output and governance constraints are prefilled. The English nlBriefPlaceholder instructs the analyst what to describe. It contains no worked example. ProblemFraming is an explicit action after text exists. It returns `candidate_unverified` frames for separate selection and confirmation. The inspected route has no example artifact, gallery, reveal, dismiss or return action. Local drafts can be restored.

The proposed first-use surface is missing. Its state is `surface_missing` and the timing claim has `semantic_test_missing`. The prior `studio-01.md` note addresses open framing. Older `followup.md` asks whether examples leak into a later generated record. That transfer question does not answer what an example does to the first mark.

## Evidence and rivals

Jansson and Smith paired a design example with the problem before participants worked. In Experiment 1, 25 senior mechanical-engineering students designed bike racks. The groups averaged about four designs each. The example group used top mounts in 71% versus 59%, suction cups in 54% versus 6%, and tire rails in 48% versus 15%. The example’s known flaw was described, and other experiments found copying even after negative features and warnings. This supports concern about immediate exposure in these tasks. It does not test a reveal after an initial mark. ([Jansson and Smith, “Design fixation”](https://doi.org/10.1016/0142-694X(91)90003-F))

A genuine rival is de-fixation instruction. Chrysikou and Weisberg randomized 89 participants among control, problematic-example and avoid-the-example-flaws conditions, then tested another 60 participants without verbalization. The avoidance instruction reduced fixation, though the first study also had more clarification and experimenter interaction. This supports a counter-instruction for immediate exposure. Delayed timing remains untested. ([Chrysikou and Weisberg, 2005](https://doi.org/10.1037/0278-7393.31.5.1134))

Self-fixation could erase the proposed benefit. Leahy and colleagues studied incoming engineering students. The self-generated initial concept was more similar to later brainstorming than the provided example, 32% versus 24%. A later Design Heuristics phase reduced similarity from 43% to 28%, with fewer concepts. Coder agreement was moderate (κ = .456), and this student workshop is not a policy-analysis setting. It warns that the first mark can anchor too. It did not compare reveal timing. ([Leahy et al., “Design Fixation From Initial Examples”](https://doi.org/10.1115/1.4046446))

Parallel prototyping is a process rival. In a study of 33 novice designers, parallel and serial conditions held prototype count, feedback quantity and time constant. Parallel work produced more diverse and better-rated designs. The study changed the design sequence, not external-example timing. ([Dow et al., “Parallel Prototyping Leads to Better Design Results”](https://doi.org/10.1145/1879831.1879836)) A 91-person study by Purcell and colleagues also found example effects varied by discipline and example. ([Purcell et al., “Fixation effects: do they exist in design problem solving?”](https://johngero.com/publications/1993/93Purcell-et-al-E%26PB.pdf))

## Proposed reveal

Provide the same fixed gallery in both timing conditions. Each card carries source or jurisdiction, population, date/version, evidence limits and unresolved fields. Include competing options without a “best” label or copy action. The immediate condition reveals the gallery before the first mark. The delayed condition reveals it after one mark is saved. Give both groups the same brief, evidence, cards, annotations, total time and interaction path. Include the same Review examples, Compare with my mark, Dismiss and Return to examples actions and the same open, dismiss and return opportunities. Record actual actions and time.

A fictional cooling-room brief could report 18 evening visits among 40 recorded visits at one site during one heat event, with no eligible-resident denominator, a stale 2024 accessible-bus audit and unavailable staffing capacity. Hours extension, shuttle and partner-site cards would share that evidence boundary. The cards cannot establish reach or effects. The analyst’s text remains a candidate mark. The evidence issuers and competent institution retain their authority.

The static equivalent is tagged HTML or PDF with identical prompt and card content in a reference section after the first-mark field. In the interface, reading and focus order follows brief, text field, save/status, Review examples, gallery heading and cards. Use a native disclosure button with aria-expanded and aria-controls. Enter and Space toggle it. Keep focus on the button, announce state, and restore the same draft and cursor on dismissal or return. Verify keyboard and screen-reader use, zoom, narrow layouts and save/reopen behavior in the rendered surface. The WAI-ARIA disclosure pattern and WCAG focus-order guidance support these choices. ([WAI-ARIA Disclosure Pattern](https://www.w3.org/WAI/ARIA/apg/patterns/disclosure/), [WCAG 2.2 Focus Order](https://www.w3.org/WAI/WCAG22/Understanding/focus-order.html))

## Study and pattern pass

A future study with appropriate approval should randomize first-time analysts between those two timings. Blindly code overlap, distinct alternatives, missing scope, evidence errors, time and reveal/dismiss/return actions. The negative control is that opening or closing the gallery alone cannot change the mark, evidence values or source status. If immediate examples yield equivalent or more distinct alternatives, no extra unsupported claims and less time, reject the delayed-reveal recommendation.

The pattern pass is P05/P15 for candidate authority, P10/P26 for semantic adequacy and informed human choice, P03 for accessible external projection, and P13 for measured value against added process cost. The proposed gallery still lacks a producer and bound artifact in the inspected route.
