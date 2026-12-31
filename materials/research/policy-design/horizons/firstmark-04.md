# Ask for the rule’s boundary before analysis starts

## Decision and local seam

Before launching policy analysis, turn an analyst’s first positive and negative examples into a small set of candidate operational rules, then ask about an input where their outputs diverge. Preserve an unanswered case as `unresolved`; do not rank one interpretation into a default. The decision is what rule the analyst intended, not whether an institution has authority to enact it.

The reusable local seam is the typed `PolicyProgram` in `policy-engine/src/polisyos/ir/governance/policy_spec.py`, followed by `PolicyGrammarCompiler.compile_and_persist_program` and `read_program` in `policy-engine/src/polisyos/policy_grammar/_impl/compiler.py`. It accepts an already authored program, persists source-bound part cases with `candidate_unverified` status, and explicitly leaves joint constraints, effects, authority and complete interpretation unestablished. The deterministic `_impl/normalizer.py` tokenizes text but does not infer rules from examples. I found no production call to `compile_and_persist_program` or dashboard authoring route in the searched source and dashboard paths. This is a scoped observation, not a repository census. For the proposed interaction, the example-to-rule producer, unresolved candidate artifact, bridge and surface are `producer_missing`, `artifact_missing`, `bridge_missing` and `surface_missing`. Semantic verification is `semantic_test_missing`.

## Evidence and rival interactions

Lau’s version-space work treats each demonstration as evidence that narrows a set of consistent programs. One action can mean opening a named file or the newest file. In the HTML-comment example, SMARTedit’s first generalization follows a coincidental word and is wrong. It shows a 36% guess, lets the user request another, then incorporates the correction so the right location later receives 93%. The paper notes that SMARTedit still predicts at low probability, while a related mixed-initiative interface can request another demonstration. This is an interaction precedent, not policy semantics. [Lau et al., “Programming by Demonstration Using Version Space Algebra,” §§2 and 5.1](https://homes.cs.washington.edu/~weld/papers/mlj02.pdf) · [Lau’s 2001 dissertation](https://ofb.net/~tlau/thesis/)

Two rivals clarify how to expose ambiguity. FlashProg offers hierarchical navigation among paraphrased programs or an active question from an input where candidates disagree. Its 29-completer study found fewer extraction errors with both and no significant completion-time difference. Clarification was preferred, though this was document extraction. [Mayer et al., UIST 2015, §§1 and 5](https://www.microsoft.com/en-us/research/wp-content/uploads/2015/11/uist15.pdf)

PUMICE asks users to define unclear concepts and missing `else` branches through conversation and GUI demonstrations. Its 10-person usability study had no control condition. This supports asking about omitted conditions, but natural-language agreement does not ground a policy rule. [Li et al., UIST 2019, §§3–5](https://www.cs.cmu.edu/~NatProg/papers/p577-li-Pumice-UIST.pdf)

Sketch-n-Sketch is output-first: edit a generated result to synthesize and preview program updates. That assumes a source program and a desired output edit, so it does not decide what an analyst meant by first examples. [Mayer, Kunčak and Chugh, OOPSLA 2018, §§1–2](https://arxiv.org/abs/1809.04209)

## Boundary case and interaction

Use a fictional cooling-room brief. The analyst’s first positive example is an occupied room at 31°C with a next-hour forecast of 29°C, labelled “open.” The negative example is an empty room at 31°C with the same forecast, labelled “do not open.” Both fit these candidate rules:

| Candidate | Operational rule | Boundary input: occupied, 29°C now, 31°C next-hour forecast |
| --- | --- | --- |
| A | Open iff occupied and current indoor temperature is at least 30°C. | Do not open |
| B | Open iff occupied and either current temperature or the next-hour maximum is at least 30°C. | Open |

The 28°C-now, 29°C-forecast occupied room is a negative control: both rules say “do not open.” Changing a display-only room label must not change either result. If the forecast is stale or unavailable, A remains decidable while B becomes `not_established`; the interface must not silently treat a missing forecast as a low forecast.

Show the two authored examples and one divergent row first. Put both plain-language rules, inputs, cutoff, output and matching examples side by side. A keyboard-operable “show rule details” disclosure reveals the exact condition and source rows. Offer “open,” “do not open,” and “can’t determine.” The first two add a positive or negative example and recompute candidates. The third preserves both and the unanswered state. Announce changes without moving focus. Use table headers and text beyond color. No motion is needed.

If unanswered, retain the distinction in the authored draft. Analysis may continue only as two labelled candidate branches if the selected downstream evaluator can preserve that fork. Otherwise keep the launch control disabled and explain the missing choice. Neither action makes the draft admissible or publishable. The competent rule owner and ordinary evidence, authority and verification paths remain necessary before any operational or public claim.

## Trial, controls and pattern pass

Compare top-ranked confirmation with a divergent-row question and unanswered option. Measure correct rule selection, false certainty, stale-forecast refusal and decision time. Keep teaching examples out of the score. Test generalization on independently authored, sealed case families. `interactions/transfer-07.md` warns that familiar examples can reward memory or answer leakage. This is rule elicitation, separate from that transfer test and from `horizons/derive-00.md` target-to-parameter synthesis. That note asks which parameter reaches a numeric target. This one asks which operational semantics explain the analyst’s examples before analysis.

Pattern pass: P04 for unresolved states, P05/P15 for candidate authority, P01/P02 for the producer-consumer bridge, and P10/P33/P38 for semantic boundary testing. Falsify this recommendation if the existing path already preserves side-by-side interpretations and unanswered state through fresh readback, or if a preregistered comparison finds no reduction in wrong rule selection over simple confirmation while raising false certainty. The trial was not run. No product work or product tests were performed.
