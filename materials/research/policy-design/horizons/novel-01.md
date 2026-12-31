# A paired novelty test for names and intervention transitions

## Decision

Should a newly surfaced policy item use an existing alias or parameter, or require a new executable operation? Reuse the current grammar when a source-bound replay preserves the operator, preconditions, direct effects, and state transition on the same world basis. Require a new primitive only when a paired replay shows behavior that no bounded composition of registered operations can express.

## What NovelGym changes

NovelGym defines novelty relative to an agent’s knowledge and perception. Transformations can change layout, entities, recipes, actions, transitions, or costs, and can compose. The paper’s axe example makes a tree breakable only after the agent uses a newly needed axe, changing an action precondition and reachable transition. Five selected transformations are evaluated across four agent types with pre-novelty, injection, adaptation, and post-adaptation phases. These measures describe game-task performance, not policy validity. ([NovelGym paper](https://arxiv.org/abs/2401.03546))

The official guide configures changed actions, preconditions, effects, entities, and layout in YAML, with Python modules for custom behavior. `train.py` adds the selected novelty configuration and novel actions to the training policy’s action space. `manual_novelty_test1.py` builds and renders the environment and prints its action set. It is an integration example, not a paired regression test. ([NovelGym novelty guide](https://novelgym.github.io/docs/environment/novelty), [`train.py`](https://github.com/tufts-ai-robotics-group/NovelGym/blob/main/train.py#L648-L686), [`manual_novelty_test1.py`](https://github.com/tufts-ai-robotics-group/NovelGym/blob/main/manual_novelty_test1.py#L387-L448))

NovelGridWorldsV2 gives a key-to-trade example where an inventory condition changes whether trade can occur. PDDL action semantics likewise separate object names from preconditions and effects. ([NovelGridWorldsV2 examples](https://github.com/tufts-ai-robotics-group/NovelGridWorldsV2#phase-1-evaluation-example-novelties), [Fox and Long on PDDL2.1](https://ocs.aaai.org/Papers/JAIR/Vol20/JAIR-2002.pdf#page=4))

## PolicyOS path and limit

`policy_grammar/_impl/mechanisms.py::MechanismCandidateRegistry` resolves a mechanism ID or alias by exact case-folded term. `PolicyGrammarIntent._validate_source` checks that a selected mechanism reference resolves to the same candidate as the action kind. This is grammar-level identity reuse. The separate `ir.kernel.MechanismTypeRegistry` owns executable parameter, read-slot, and write-slot contracts.

The N4 producer in `runtime/quality/candidate_mechanism_registry.py` expands authored policies through `_grammar_parameter_variants`, which enumerates bounded minimum, current, and maximum values. `_resolve_action` requires the action kind to match a candidate lever, the target to resolve in the selected world, and the registered mechanism to write that slot with valid parameters. `execute_candidate_mechanism_registry` persists a receipt with candidates marked `candidate_unverified`; `read_candidate_mechanism_registry` reopens exact sources and recomputes it. N6’s `design_search_portfolio._prepare` reads the registry before compilation and simulation. Search remains bounded to registered actions. A grammar alias alone neither adds a transition nor canonicalizes an `InterventionSpec.kind` for N4.

Grounding admission is a distinct path. `grounding_admission.py::_matching_existing_atom` can match target, outcome, estimand, sign, scope, and population while leaving operator proof unresolved. It records `signature_only`. With valid CG1 and CG2 certificates, `_decision_kind` returns `non_new` without a registry patch. `grounding_phrasing_defense.py` projects the match kind and quarantines an unregistered operator mimic while an established alias mirror clears that risk. `non_new` is a conservative disposition here, not proof that the operations are equivalent.

## Exact paired discriminator

Use a deterministic toy rollout, not a claimed NovelGym result. Fix the state, objective, costs, observation encoding, and action IDs. At step 0 the actor is beside one oak log, has no axe and has zero wood. The goal is four planks.

- Baseline `break_log` removes the log and adds two wood. `craft_plank` consumes one wood and produces four planks. The task succeeds in two actions.
- The renamed baseline exposes the same log as `field_timber` through an alias. It keeps the same action, preconditions, effects, and IDs. The exact trace and final state match the baseline.
- The changed-affordance case adds an axe requirement to `break_log`. From the same state, `break_log` fails with no wood change. The actor uses `pick_up_axe`, retries `break_log`, then crafts four planks. The task succeeds in four actions with an additional state transition.

Feed the paired cases through the existing `PolicySpec`, `ProblemFrame`, `WorldModelRecord`, mechanism registry, N4 receipt, and N6 consumer. Keep a stale or unavailable axe source unresolved so the new branch remains a candidate and cannot change the supported baseline. A successful discriminator preserves the baseline key and N6 result for the name-only control, detects the changed guard and trace while holding the item name constant, and refuses to call the changed action an alias until a registered operator and verifier can replay it. Removing the new guard while keeping the name is the negative control. This experiment is proposed and was not run.

The rival explanation is an observation or action-space shift. NovelGym can expand object encodings and action menus, so a changed score may reflect representation instead of changed mechanics. Hold those inputs fixed and compare state deltas. Game adaptation success cannot establish real policy effects, legal authority, institutional capacity, or population outcomes.

## Recommendation and pattern pass

Use the existing grammar alias, facet, or bounded-parameter path when transition replay is equal. Add a primitive only when a named, complete registered-action denominator cannot reproduce the changed precondition and direct effects. Extend the existing mechanism owner, then route its content-bound contract through N4, the N6 consumer, and independent semantic verification. An absent executable operator is `producer_missing`; an unverified transition is `verification_missing`. A UI surface is out of scope for this research test.

P01/P02 require a real producer-to-consumer chain. P05/P15 keep candidate output from becoming authority. P10/P38 require the transition itself to decide the case, not a label or matching signature. P13/P27 favor current owners. P29 requires a real semantic run before a benchmark can support a capability claim. One unresolved question is whether PolicyOS can reuse a registered operator whose source identity stays fixed while its transition model changes by effective date. That needs a versioned replay case.
