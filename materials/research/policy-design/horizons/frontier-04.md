# A relational recipe should compose a target candidate only after target replay

## Decision

Should the candidate registry learn a multi-step recipe from source programs and instantiate it in an unseen target domain? Keep target-local composition as the baseline. Extend the registry only if structural mapping produces a replayed target program on withheld cases that current enumeration and surface retrieval miss. A recipe proposes a program. It cannot establish empirical effect, legal eligibility, or permission in the target.

## Evidence

I read the full paper’s mapping account and Experiment II. In the military-to-medical radiation task, a structural mismatch lowered transfer even though the source solution fit. Retrieval also fell without a hint. [Gick and Holyoak, *Cognitive Psychology* 12, 1980, Experiments I–II](https://reasoninglab.psych.ucla.edu/wp-content/uploads/sites/273/2021/04/Gick-Holyoak1980Analogical-Problem-Solving.pdf)

I read Gentner, Loewenstein, and Thompson’s full article and three negotiation studies. Comparing two cases improved novice schema abstraction over studying those cases separately. In the face-to-face study, guided comparison produced contingent contracts in 18/20 dyads, simple comparison in 14/20, separate-case study in 11/20, and no training in 7/19. This was one undergraduate salary-negotiation task, so policy validity remains open. [Gentner et al., “Learning and Transfer,” *JEP* 95(2), 2003](https://groups.psych.northwestern.edu/gentner/papers/GentnerLoewensteinThompson03.pdf)

I read Kim and Linzen’s COGS paper, especially its split design and lexical-versus-structural analysis. COGS holds out combinations of familiar primitives and structures. Transformer and LSTM models reached 96–99% on an in-distribution test and 16–35% on the generalization set. Structural combinations were harder than lexical combinations. COGS tests synthetic semantic parsing; grounded program composition remains open. [Kim and Linzen, COGS, EMNLP 2020, §§3 and 5.2](https://aclanthology.org/2020.emnlp-main.731.pdf)

I read Botea et al.’s full Macro-FF paper, including its representation and benchmark results. It learns ordered operator sequences with variable mappings from training plans and applies them to new instances in the same PDDL domain. In Pipesworld No-Tankage, macros solved four additional problems and failed on three previously solved instances. This supports measuring method reuse and regressions. Its evidence is within-domain planning. [Botea et al., “Macro-FF,” *JAIR* 24, 2005, §§1, 3, and 5.2](https://www.cs.cmu.edu/afs/cs/project/jair/pub/volume24/botea05a.pdf)

## Existing path and scoped gap

`runtime/quality/candidate_mechanism_registry.py::_compose_policy_sequence` composes atomic candidates into ordered `step_i` actions with prerequisites. It requires the same problem frame and schedule, and rejects temporal, nested-composition, and mechanism-design semantics. `_assemble` enumerates bounded sequences, persists a candidate-only receipt, and `read_candidate_mechanism_registry` reopens inputs and recomputes it. `design_search_portfolio.py::_prepare` reads the registry for N6. An integration test reopens 36 pairs in one frame.

The path carries source refs, target slots, read/write slots, direct changes, and prerequisites. It has no typed correspondence from source-program roles to target operations, slots, and time windows. This is a scoped inference from these owners. [designlab-03](../designlab-03.md) concerns empirical effect transport; [interactions/transfer-01](../interactions/transfer-01.md) concerns shared-capacity comprehension; [derive-07](derive-07.md) concerns same-grammar search macros; [novel-00](novel-00.md) concerns whether existing operators express a changed transition. This case asks whether a prior multi-step program can be reconstructed under a target mapping. Inputs would be two content-bound source program refs, the selected target frame, world, and registry, plus target capacity, use, and release records with rule and time bindings. The transfer producer, recipe artifact, registry bridge, and semantic replay are `producer_missing`, `artifact_missing`, `bridge_missing`, `verification_missing`, and `semantic_test_missing`. The N6 consumer exists. Surface is `surface_out_of_scope`.

## Paired replay

Compare two synthetic, surface-different source examples with the same relation: stock 12, reserve 6 for A, observe use 4, release 2, then reserve 8 for B. The recipe records `available_after = available_before - actual_use`, binds release to effective time, and requires it before the next reservation.

Instantiate the recipe in a withheld synthetic target domain of repair-crew hours, using target-registered reserve, work, and release operations. With target stock 12, A’s verified use of 4 and release of 2 at 10:00, then B’s request for 8 at 11:00, replay yields 8 available and then 0. The structural-reversal twin keeps words and amounts but makes release effective at 12:00. At B’s 11:00 deadline only 6 are available, so the composition cannot pass. A stale use record or unavailable release time yields `not_established`; source examples cannot fill that premise. A display-only relabel with target identities, rules, evidence, and graph fixed must preserve expansion and result.

Compare target-only enumeration, nearest-template or lexical retrieval, and relational mapping under one work budget. Hold out target names and composed structures. Score exact expansion, conservation, ordering, target replay, work, and false passes on reversals. Remove the release edge as a negative control and change an unrelated pool as a neutral control. No runtime experiment was run. Successful replay yields a `candidate_unverified` target program. Target-specific evidence, empirical validation, and institutional legal eligibility keep their own producers and consumers.

## Recommendation and pattern pass

Use a versioned, source-bound relational recipe only if it reaches the normal registry and N6 replay. Keep target-local search if it finds the same held-out programs at comparable cost. P01/P02 cover the missing producer-to-consumer chain. P05/P15 keep proposals candidate-only. P07/P08 bind rule versions and separate effective from observed time. P10/P29/P38 require semantic expansion and a reversal case. P32/P37 keep target evidence resolved and classify the predicates. P13 limits machinery; P14 prevents repeated source cases from inflating support.

Falsify the extension if local search reconstructs the same programs at similar work, if mapping passes the deadline reversal, or if it survives removal of release evidence. It also fails if recipe status changes target legal or effect eligibility without target evidence. Acceptance requires exact expansion on the aligned case, a different result on reversal, and unchanged semantics after display-only relabeling.
