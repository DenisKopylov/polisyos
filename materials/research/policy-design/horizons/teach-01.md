# Contrastive ProblemFraming Help Must Separate Thresholds From Mandate Authority

Candidate research. I inspected source and tests but ran no code, tests, or participant study.

## Decision and overlap

Should managed ProblemFraming add a contrastive explanation of why a policy case changes? A numeric cutoff determines who qualifies under a rule; mandate scope determines which population the institution may cover. If both change together, a learner may credit the cutoff for a change caused by scope, or mistake a hypothetical scope extension for an authorized act. The teaching question is whether users can identify these causes independently and transfer that distinction to a new domain.

This differs from adjacent work: `interactions/agenda-00.md` separates candidate questions from a competent mandate owner; `interactions/threshold-00.md` concerns measurement and capture-rule changes; `followup.md` asks whether questions change actions and who selects goals. Here the tested distinction is independent numeric eligibility versus institutional scope.

## Confirmed product path

`framing_proposals.py::_drafts` currently makes a hard user choice for relative-percent versus percentage-point interpretations and makes soft external-fact questions from compiled evidence needs. Its frames preserve the same constraints, target population, jurisdiction/time, and lever space while changing the numeric target. It does not generate a threshold-versus-mandate comparison.

The framing contract records option effects and affected scope IDs, and marks drafts `candidate_unverified`. Upstream `DesignProblem.authority_profile` contains requester authority, requested level, mandate text, and authority references; the frame variant does not carry a separately verified mandate act or issuer competence. Selection remains `conditional_n4_planning_only`; `generation_cycle.py::compile_and_run_recursive_generation_cycle` enforces candidate-only framing execution. `ProblemFraming.tsx::ProblemFraming` displays the unverified status and supports frame selection or answering an unknown.

Mirrored tests cover persistence and use, not teaching: `test_local_proposal_and_answer_replay_once_with_no_implicit_choice` follows a numeric interpretation through persisted revision and N4 selection; `test_selected_framing_governs_live_n4_and_replays_history` exercises served selection; the dashboard hook test rejects a measured framing with an unresolved user-choice unknown. These checks establish no current teaching path and no current misleading behavior. They do not test independent threshold/scope variation or transfer.

## HCI evidence and inference

Van der Waa et al. ran two fictitious diabetes self-management advice experiments (45 participants each). Rule-based contrastive explanations improved identification of a decisive factor in a described case, but not prediction of system behavior; participants struggled to generalize and followed advice even when it was wrong. That supports measuring transfer and wrong-cause attribution separately, but says nothing about legal authority. [Study](https://doi.org/10.1016/j.artint.2020.103404)

Buçinca et al.’s CHI 2025 study used five conditions in fictional exercise recommendations. With 628 participants, a predicted foil improved independent decision skill over unilateral explanation; objective learning was not significantly different from a foil based on the participant’s prior choice. The contrastive conditions still showed overreliance. This supports testing the comparison, not assuming it teaches mandate authority. [Full paper](https://kgajos.seas.harvard.edu/papers/bucinca2025contrastive.pdf)

Cheng et al.’s randomized university-admissions study (199 non-experts) found interactive explanations improved comprehension at a time cost, while trust ratings did not change. Evaluate correct reasoning and transfer, not confidence as a learning proxy. [Study](https://doi.org/10.1145/3290605.3300789)

## Keep rule inputs separate

OpenFisca’s `Reform.modify_parameters` deep-copies baseline legislation parameters, applies a modifier, and stores the returned parameter tree. Its matching `test_modify_parameters` adds a boolean parameter with date-indexed values and checks the value at a 2013 instant. Official docs describe legal numbers and applicable-region lists as legislation parameters, distinct from person-specific variables. This is a useful modeling analogue: keep the threshold and scope values separately addressable, then evaluate both; do not collapse scope into a threshold explanation. The cited test proves persistence/time lookup, not crossed scope behavior or authority validity. [Function](https://openfisca.org/doc/_modules/openfisca_core/reforms/reform.html#Reform.modify_parameters) · [matching test](https://github.com/openfisca/openfisca-core/blob/main/tests/core/test_reforms.py) · [parameter model](https://openfisca.org/doc/key-concepts/parameters.html)

## Crossed probe and closure

A one-pair explanation is cheaper and may help, but it can leave the other cause unstated. The crossed display makes both independent inputs observable. For a compact reference case, use a baseline income limit of $40,000 and mandate covering County A. Candidate changes are a $45,000 limit and a mandate extension adding County B. “Yes” means eligible in that candidate scenario.

| Person | Current rule | Threshold only | Mandate only | Both |
| --- | --- | --- | --- | --- |
| County A, $42,000 | No: threshold | Yes | No | Yes |
| County B, $35,000 | No: mandate | No | Yes | Yes |
| County B, $42,000 | No: both | No | No | Yes |
| County A, $35,000 | Yes: control | Yes | Yes | Yes |

Compare no helper, one contrastive pair, and the crossed display at equal information and time. Train on these four rows, then measure holdout transfer to a different policy domain with new labels but the same logical structure. Score threshold-only, mandate-only, and joint-change identification, false mandate attribution, response time, and confidence separately. The County A/$35,000 row is a negative control. Removing or staling mandate evidence must make mandate-dependent branches unresolved while leaving the threshold-only result unchanged. In a real case, the “mandate only” and “both” columns remain hypothetical until the current act, issuer competence, and effective date are verified. No participant study was run; semantic tests can establish displayed branch correctness, not human learning.

Pattern pass: P05, P10, P15. No current authority leak was found in the inspected path. A claimed teaching capability is `producer_missing`, `verification_missing` for mandate provenance, `surface_missing` for the two-factor comparison, and `semantic_test_missing` for transfer. Acceptance requires exact crossed outputs, the unchanged control, source-sensitive degradation when mandate evidence is stale, and correct held-out transfer before claiming teaching effect. If the one-pair helper transfers equally well at equal cost without more authority confusion, keep it.
