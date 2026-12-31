# Policy Design Case Failure And Repair Patterns

Owner: `team-policyos-runtime`
Source of truth: the root `AGENTS.md` and this register.

This is the on-demand register behind the root `AGENTS.md` failure lens. Use it when changing Policy Design Case, governance, evidence, runtime quality, producer, API, dashboard, export, or research-plan behavior.

## How To Use

- Before design: identify which pattern IDs the change could create or close.
- During exploration: record existing anti-patterns found in touched code instead of treating them as background noise.
- During implementation: prefer the correct pattern in the register over new contract vocabulary.
- Before closeout: mention any relevant pattern IDs in the PR or final summary when the change is governance-significant.
- Keep this register compact. Add a new row only for recurring or systemic failures; move long examples to ADRs, plans, or backlog docs.

## Capability Reality Check

Capability = `typed contract/artifact + producer + persisted artifact/event + orchestration bridge + consumer + verification + external/audit/API/dashboard surface or explicit out_of_scope + negative/e2e semantic test`.

If any part is missing, do not call the capability implemented. Mark it precisely as `absent/unallocated`, `contract_only`, `producer_missing`, `artifact_missing`, `bridge_missing`, `consumer_missing`, `verification_missing`, `implemented_but_not_orchestrated`, `surface_missing`, `surface_out_of_scope`, or `semantic_test_missing`.

| Label | Meaning |
| --- | --- |
| `absent/unallocated` | **Weaker than every label below.** No admitted prerequisite chain exists at all: no typed contract, no owner, no producer, no consumer — and no canonical owner has been appointed. Use it when the stronger labels would *overstate* what is present, and say which prerequisite is missing. Prose, a research contract, or a plan section is an input, not a chain: a substantive Markdown procedure is still `absent/unallocated`, never `contract_only`. |
| `contract_only` | Type/schema/status exists, but no producer, consumer, or workflow uses it. |
| `producer_missing` | A consumer expects an event/artifact, but no deployed producer emits it. |
| `artifact_missing` | Producer logic exists, but the artifact/event is not persisted, queryable, or replayable. |
| `bridge_missing` | Producer and consumer both exist, but orchestration does not connect them. |
| `consumer_missing` | Artifact/event is produced and persisted, but no downstream reader acts on it. |
| `verification_missing` | The chain is wired, but no automated check proves the end-to-end behavior. |
| `implemented_but_not_orchestrated` | A component works in isolation but is not integrated into the runtime workflow. |
| `surface_missing` | Internal capability exists, but API, dashboard, audit, export, or public surface cannot inspect it. |
| `surface_out_of_scope` | No external surface is intentionally provided; the rationale and owner are documented. |
| `semantic_test_missing` | Structural tests pass, but no test proves content-level adequacy or correct authority semantics. |

`semantic_test_missing` capabilities cannot graduate to `implemented`.
Semantic tests should live next to the relevant unit/integration suite, or in a
dedicated semantic/regression fixture when the behavior spans producers. They
must verify content-level adequacy, not only constructor validity, field
presence, checksum integrity, or schema compatibility.

## Register

| ID | Anti-pattern | Correct pattern | Diagnostic question | Closure move |
| --- | --- | --- | --- | --- |
| P01 | Contract-only capability | Demonstrated capability chain | Does the typed event/status/packet flow from real input through producer, persisted artifact/event, bridge, consumer, visible effect, and negative test? | Prove the full chain before claiming capability. |
| P02 | Component sophistication with thin orchestration | Bridge-first orchestration | Do mature components exchange binding artifacts, or only coexist? | Add explicit workflow bridges, especially evidence -> `ClaimRecord` -> lifecycle. |
| P03 | Internal richness with poor external surface | Multi-audience projection | Can PUBLIC/REVIEWER/EXPERT/MACHINE surfaces inspect what the internals know? | Expose typed projections for assurance, invariants, uncertainty, status, and contestability. |
| P04 | Status enum proliferation | Composed status lattice | How does the new status combine with support, publishability, readiness, faithfulness, freshness, admissibility, validity, overridability, and review action? | Keep local statuses, but define cross-status composition rules and mixed-status tests. |
| P05 | Authority dilution | Purpose-scoped authority boundary | Can downstream code confuse projection/diagnostic/package/export with authority? | Boundary/public/closeout artifacts must declare `authoritative_for` and `may_not_use_for`, with consumer-side enforcement. |
| P06 | Shim drift / canonical ownership ambiguity | Sunset-enforced canonical ownership | Are anchors or tests using deprecated compatibility paths or accepted legacy behavior? | Use canonical owners; preserve shim sunset dates, behavioral legacy retirement criteria, and deprecation warnings. |
| P07 | Schema versioning without rule evolution | Rule-versioned semantic replay | Can old closed cases replay under the exact schemas, taxonomies, and rules that closed them? | Store rule/taxonomy version refs and add replay, migration, grandfathering, and reissue behavior for tightened rules. |
| P08 | Time semantics fragmentation | Time-role algebra | Are legal, policy, data, observation, valid, transaction, ingestion, publication, detection, forecast, freshness, retention, and replay times distinct? | Model time roles explicitly and block, transform, project, or limit mismatches. |
| P09 | Implicit soft gates | Owned warning lifecycle | Do warnings have owners, aging rules, accepted-deficit policy, escalation rules, and closeout/publication impact? | Convert soft gates into owned warning lifecycles; test warning aggregation and aging. |
| P10 | Structural-only validation | Semantic adequacy validation | Does "pass" mean semantic adequacy, or only required fields/checksums exist? | Add semantic probes, expert-disagreement fixtures, negative controls, or adversarial cases. |
| P11 | Failure-only memory | Balanced learning memory | Does cross-run learning capture successes as well as failures? | Add success-pattern retrieval/reuse where failure lessons are used. |
| P12 | Producer fragmentation | Producer handshake protocol | Do Lex/Fabric/Scholar/Foundry/Scientist coordinate before post-hoc conflict detection? | Use shared concept/scope handshakes before producer emission where meaning must align. |
| P13 | Contract gravity well | Proportional governance | Does a required gate/artifact justify its marginal cost for producing a valid PDC? | Make requirements authority-level-gated or optional unless their value is load-bearing. |
| P14 | Raw evidence count inflation | Effective independence accounting | Do multiple sources collapse through shared data, authors, methods, lineage, prompts, institutions, or assumptions? | Report effective independent evidence count and collapse reasons before claiming strong support. |
| P15 | LLM speculation laundering | Candidate-to-authority firewall | Can LLM-generated risks, claims, legal readings, participation claims, or method choices become authoritative without producer evidence? | Keep LLM output as `candidate_unverified`, `rejected_speculation`, `typed_blocker`, or `limitation` until producer authority validates it. |
| P16 | Epistemic-regime laundering | Gate-owned regime declaration | Can a design claim risk-regime precision without evidence, or hide available evidence behind precaution/robustness language? | Classify epistemic regime on the A-side, per claim, with asymmetric false-precision penalties and downgrade/upgrade firewalls. |
| P17 | Decomposition / partial-equilibrium laundering | Coupling-gated composition | Is whole-design authority assembled from parts before decomposition validity and cross-effects are grounded? | Prove modular or near-decomposable boundaries before composing authority; entangled cases need system-level evidence or downgrade. |
| P18 | Streetlight measurability laundering | Measurability adequacy declaration | Are measurable proxies optimized and projected as if they exhausted the policy value? | Represent unmeasured/qualitative constructs as limitations or ignorance, with proxy validity and value-loss disclosure. |
| P19 | Aggregation laundering | Subject-granularity and aggregation validity | Does evidence at one aggregation level close claims at another level without ecological-error checks? | Emit aggregation-validity records and block or limit individual/group/jurisdiction scope drift. |
| P20 | Normative choice laundering | Authorized value-choice provenance | Does the system or LLM silently choose objectives, social weights, or value tradeoffs? | Require authorized value inputs, show alternative schedules, and expose multi-principal incompatibilities rather than resolving them silently. |
| P21 | Capacity-feasibility laundering | State-capacity grounded feasibility | Does a design assume administrative, fiscal, enforcement, or delivery capacity that the actor lacks? | Ground capacity assumptions and make absent capacity a blocker, limitation, or design-to-build-capacity obligation. |
| P22 | Mandate-legitimacy laundering | Mandate and legitimacy authority | Are goals or social weights treated as authorized without participation, legal mandate, or governance provenance? | Emit mandate/legitimacy records before objectives and value weights can close. |
| P23 | Stakes and commitment laundering | Stakes/reversibility-gated floors | Are low-stakes or reversible evidence floors applied to irreversible, high-stakes, or catastrophic commitments? | Classify stakes, reversibility, and option value; raise floors or require adaptive/precautionary design when needed. |
| P24 | Strategic-response laundering | Response-model validity | Are pre-policy effects transported into a post-policy world whose incentives and behavior change? | Model Goodhart/Lucas/performativity/capture response or limit claims and route response back into system dynamics. |
| P25 | Search-control laundering | Replayable search frontier boundary | Is a search frontier, best-so-far candidate, or control-plane summary projected as exhaustive, replayable, or authoritative? | Persist `SearchLedger`, search incompleteness, budget cutoffs, and frontier provenance; keep frontier support separate from producer evidence. |
| P26 | Responsibility-integrity laundering | Mandate-bounded human decision integrity | Does the system shift responsibility to a human who was not informed enough to approve, or does the human shift responsibility back to "the AI"? | Require mandate-bounded `HumanDecisionRecord`, active choice for high-stakes/value-laden decisions, disconfirming evidence, and responsibility-integrity checks. |
| P27 | Parallel re-implementation / canonical-owner bypass | Owner-first placement | Does an existing module already own this concept, or is new logic (a type, engine, gate, planner, or fixture) being created beside it — often named by slice/plan (`gy_*`, `slice0_*`) instead of by domain? | Locate the canonical owner by concept (grep the concept root across the owning packages) and extend it; route slice work into the owner and delete the parallel copy. Watch the dual symptom: orchestration over-concentrated in one slice god-file while thin wrappers proliferate — both are placement-by-slice-identity, not by owner. |
| P28 | Additive migration / un-strangled legacy | Strangle-fig replacement | After adding the better approach, can the superseded path still be reached by default (a fix gated behind a default-off flag, legacy left callable, zero deletions on a "replace/subordinate" change)? | Fence or delete the predecessor in the same change, flip the default to the corrected path, and record the sunset/guard so the two cannot coexist. A replacement that only adds a layer over the legacy default has not migrated anything. |
| P29 | Authorial proof / self-attested artifact | Recompute-from-live evidence | If the committed proof/benchmark/closure artifact were deleted, would the validator reproduce it from a real run — or does it only check shape/refs over a hand-authored payload (placeholder ids, round `…T00:00:00Z` times) or a strawman fixture corpus where the metric is vacuous, or only confirm that marker strings / field names are present while the runtime property it guards is broken? | Emit proofs from the real path; validators must re-derive the claim from live code/artifacts and fail on drift; benchmark substrates must be representative (real corpus or a declared `surface_out_of_scope` rationale), not trivially separable fixtures; the drift-check/self-check itself must FAIL on a corrupted artifact (verify the verifier) — a `--corrupt-field-drift-check` that returns success on a corrupted input is decorative. A gate/contract for a semantic property (a runtime cap, a round-trip, a strangle, a promotion rule) must **exercise the real runtime** (import + run the real path and assert the property holds/fails), not confirm that marker strings or field names are present; prove it with the *remove-the-property-keep-the-markers* probe — if the gate stays green when the runtime semantic property is deleted but its marker strings remain, the gate is form-based and must be rewritten to behavioral. **Stopping point (do not regress infinitely):** a verifier is *complete-by-construction* when it is GENERIC over the actual source of truth — it derives its check set from the runtime's own rejection reasons / the artifact's own schema fields / the actual objects (no hand-enumerated list), walks them recursively (including list elements and nested objects on a fully-non-default sample), and its exemptions are GENUINE constraints (a "justified default-only" field must be truly type-constrained, e.g. a `Literal`/discriminator, not a `str` loophole). Once it is generic with genuine exemptions, coverage of FUTURE additions is governed by THIS rule + review — not by recursively verifying the verifier. An audit that can only construct a HYPOTHETICAL future field/root that would escape a GENERIC mechanism (rather than an actual present gap or a non-generic enumerated set) is a GO, not a NO-GO; do not add another meta-level. |
| P30 | Provenance-named modules (plan/slice/wave-scoped file names) | Domain-function naming with discovery breadcrumbs | Does the module/file/symbol name describe the capability it owns, or only the plan/slice/wave that created it (`gy_*`, `slice0_*`, `wave5_*`)? Would an implementer grepping by concept find it and its relatives, or re-create them? | Name modules by the function they own, not their birth plan (`workspace_loop.py`, not `gy_loop.py`). If a provenance prefix is truly unavoidable, the module docstring must name the canonical owner(s) it extends and link related modules so the next implementer reads them before writing a parallel file. Provenance naming is the upstream enabler of P27. |
| P31 | Instance-patching over structural invariant (enumerate-and-route) | One chokepoint/invariant for the whole class | Is the fix closing the one named site while a sibling consumer/intake/surface of the SAME class stays open — so a synonym, another consumer, or another producer reopens it next round? | When a defect is an instance of a class (e.g. "authority emitted from unverified evidence", "bytes leave a surface without the admission gate"), close the class with ONE structural chokepoint/invariant — single intake AND single emission — not a per-site patch. Prove no sibling bypass by enumerating every write/read/intake of the class and grepping that each routes through the chokepoint. |
| P32 | Trust-by-form (presence/shape/string/keyword/self-attestation = permission; absence = permission) | Resolve-bind-verify evidence intake, fail closed on absence | Does an authority/promotion/Ring-2 decision admit evidence because a ref/field is PRESENT, well-SHAPED, name/keyword-matched, or self-stamped with a verifier role — or because it RESOLVES to a committed artifact, CONTENT-BINDS by hash to THIS claim/graph/program/port, and carries VERIFIER (non-producer) provenance? Does absence grant, or fail closed? | Admit evidence for an authority decision only via resolve + content-bind + verifier-provenance; presence/shape/keyword/string/inline/self-attestation is not evidence; unresolved/mismatched/missing → cap/block, never grant. This operationalizes P05/P10/P15 for reference-based evidence and is the unifying root behind `model_construct` bypass, synthetic-as-measurement, `no_authority->allowed`, keyword-feedback, and presence-of-ref laundering. |
| P33 | Witness-as-spec / teaching-to-the-test | Property fix + adversarial-variant self-generation | Does the fix make the EXACT acceptance/audit probe pass while a near-variant (synonym, malformed input, present-but-fake ref, cross-bound id, another consumer) re-breaks it? Is the probe being treated as the specification? | Fix the general property the probe samples, not the probe. Before claiming done, self-generate and pass adversarial variants of every probe (synonym, malformed, present-but-fake, partial-bind, sibling consumer). An audit probe is a witness, never the spec. |
| P34 | Premature-green via uncompleted exclusion | Completed isolation before exclusion | Is a failing test/lane excluded by calling it "honest-empty" or "unrelated / pre-existing dirty worktree" WITHOUT a completed revert/stash isolation proof? Could the change itself have caused it, or is a broken downstream state (inconsistent manifest, blocked-used-as-conversion) being asserted honest? | Complete the isolation — revert/stash only the change and confirm the failure is independent — before excluding it. Prove an "honest" downstream state is actually honest (consistent top==summary status, no laundering), not merely relabeled from a fail. |
| P35 | Sampled-denominator generalization | Full-set enumeration by script | Is a SET-LEVEL fact (a count, a distribution, "all of them are X", "the field is always null") derived from opening one member, a truncated `grep -A N`, a frontmatter summary, or a **search index / connector / ranked query** — rather than from walking the whole set? Would the claim change if the set had one more member than you looked at? Can you name the **path denominator** and the **file-type denominator** the number was measured over? | Produce every set-level fact with a script that walks the complete set and prints the denominator, then quote the denominator with the fact. Never generalize from a sampled member, and never let a truncated context window define a set boundary. **An index is not a denominator in either direction:** a ranked/indexed result cannot establish an absence (it may not have looked), and it cannot establish a positive count either (it may omit a member the tree contains) — settle every literal census by a complete walk at the pinned ref (`git grep` over the ref), and state both denominators beside the number. A patch-only overlay is not the whole source tree: compose the pinned complete tree with the selected postimages before enumerating production callers. Applies to enums, registries, manifests, pools, finding registers, and file censuses alike. |
| P36 | Authority by adjacency | Cite the finding by ID, not the prose around it | Is a downstream document relying on a sentence from an authoritative source that was NOT the source's finding — an aside, a motivating example, an explanatory paraphrase — and treating it as carrying the source's authority? Can you name the finding ID that the relied-upon statement IS? | Cite the finding by its ID and reproduce set-level and arithmetic claims from the pinned owner rather than from the citing document. A document is authoritative only for what it establishes; the prose around a finding carries the document's tone, not its warrant. When correcting such a chain, follow every dependent BINDING (grep the key/ID), not only the narrative that reads wrong. |
| P37 | Declared gate predicate | Predicate-provenance classification, fail closed on a declared premise | The contract names a gate. For each predicate that gate DEPENDS ON — completeness of a declared basis or denied-use set, neutrality of a shared artifact, a consumer's "would the action have changed?", the arrival of an expiry/correction event, adequacy of a named discriminator, membership of a frozen set — is it RECOMPUTED by the procedure, or SUPPLIED by the party the gate is meant to constrain? Would the gate still return green if the declaration were false? Is the deciding predicate itself frozen at admission, or can it still be chosen after the transaction begins? | Label every load-bearing predicate as exactly one of `recomputed` (derived from a controlled artifact/history), `independently_reconciled` (observed against a second, non-producing source), `consumer_asserted`, `institutionally_supplied`, or `not_established` — and freeze the label at admission. A gate whose decisive predicate is `consumer_asserted`, `institutionally_supplied`, or `not_established` must fail closed or degrade its claim; it may not return a positive. This is `S0-K06` applied to the gate's own predicate rather than to the statement it guards: the authority band forbids a declared unknown INSIDE a gate exactly as it forbids one inside a published claim, and a candidate-grade predicate cannot carry an authority-grade gate. Prove it with the *falsify-the-declaration* probe — make the declared premise false while leaving its declaration intact; if the gate stays green it is testing the declaration, not the property. |
| P38 | Proxy gate — the implementation stands in for the property | Property-constructed gate with a named divergent case | A gate is built to decide some property, but it turns on a cheap adjacent stand-in — an exit code, a field's *name*, a `file:line`, a byte diff, a program root, a prefix. The stand-in agrees with the property nearly everywhere and diverges **precisely at the boundary the gate exists to police**, so the gate is confidently wrong exactly when it matters. Can you name one case where the property holds and the implementation says no, or the property fails and the implementation says yes? | Before writing or accepting a gate, state the property in one sentence, state what the implementation actually tests, and **name one divergent case**. If none can be constructed, the implementation *is* the property. If one can, either the gate consults the context that distinguishes them, or the divergence is recorded as a declared, bounded limitation — never left implicit. Falsifier: replace the proxy while holding the property fixed, then change the property while holding the proxy fixed; a gate that tracks the proxy rather than the property is a P38 instance. This applies to a procedural rule in a plan exactly as it applies to code. |
| P39 | Budget that counts the record it mandates | Cap over mechanism paths, with the mandatory record set named and excluded | A task declares a path or size cap, and the same governing instructions force it to write artifacts the cap counts — the plan that must record each new terminal duration, the journal, the register/report/inventory family, the test that pins the very constant being changed. The cap is therefore short by the number of its own mandatory companions, and the task stops on ARITHMETIC rather than on its property. Does the declared budget reserve a slot for every artifact this task's own binding instructions force it to write? | Count **mechanism** paths only; name the record companions explicitly and hold them outside the count. A path that exists only because another path changed — a test pinning a constant the change moves, a generated report, a plan line the binding instruction demands — is not an independent path. Falsifier: subtract the mandatory companions from a stopped cluster's measured cut; if the remainder fits the declared cap, the stop was arithmetic, not scope. Never resolve it by splitting one mechanism across commits to fit the number — that buys three reviews of one thing and proves nothing extra. |
| P40 | Ladder repair — closing escapes one level at a time | Class-first disposition: bucket the finding, then widen or declare | Each independent review returns one escape; each round closes it correctly; the next round finds the same escape one level deeper — file scope, then module scope, then intra-function scope; entry file, then transitive chunks, then the interpreter. Every repair is right and the sequence does not terminate, because the mechanism observes a quantity narrower than the property it gates. Is this finding a NEW class, or the same class one level down — and can you already name the level below the one you just closed? | On the **second** finding of one class, stop repairing and decide. Either widen the mechanism to the quantity the property actually needs, or record a **declared bounded residual** with its scope, and run its falsifier: name the smallest capability that would close it and confirm that capability does not exist here — if it does, the residual is an omission, not a limitation. Thereafter a finding of an already-declared class is a **worked example**: it folds into the limitation, consumes no repair round, and cannot trigger code. Give reviewers the bucket rule in writing, so their findings arrive classified rather than counted. |
| P41 | Red of unknown provenance | Provenance measured by replay from the correct base, plus an intersection proof | A gate is already failing when a task arrives. Its ownership gets ASSUMED rather than measured, and the assumption goes wrong in both directions: a genuinely inherited red is treated as an absolute blocker and stops work that owns none of it, or the task's OWN breakage is replayed from a base that already contains it and is handed to another team as inherited debt. Did you reproduce this red from a base that predates ALL of your own work, and prove your changed paths intersect the gate's complete input denominator at zero? | Replay the exact command from the correct base and prove the empty intersection. For an ordinary cluster the base is its entry commit; **for a closure or handoff the base is the SLICE's own base**, because a slice that breaks something in cluster 3 will replay it faithfully at cluster 20 and export it as somebody else's debt. Reproduces **and** disjoint -> inherited: record it, name the owner, proceed; it blocks only tasks that own it. Does not reproduce -> it is yours; name the introducing cluster. Cannot be replayed at that base -> `not_established`, and never choose a nearer base to make a replay possible. |

Notes:

- P04/P05 registry replay check: after a refused selection, can a compatibility
  alias, embedded entry or sibling reader restore the reference or a passing
  claim status? Project the refusal once across the supported fields, preserve
  producer issues by claim, and recompute the claim and report together.
  Test a round trip with a stale selection and an independent claim.
- P15 extends P05 for LLM-generated content. Both require consumer-side
  `authoritative_for` / `may_not_use_for` enforcement, but P15 also needs
  source classification such as `deterministic_producer`, `llm_candidate`,
  `llm_critic`, and `llm_drafter`.
- P10/P15/P33. Can a proposal survive validation while a label changes the
  operator, an exception disappears, or the model adds a valid behavior setting?
  Compare the declared action and its terms in both directions. Reopen the
  saved candidate and check who actually gained or lost in the executable
  graph. Keep a conflicting recording as a refusal case. Give a newly scoped
  experiment its own draft, identity and parent reference.
- P07/P38. Does a retry displace the next recorded role? Reconcile the
  request sequence with the remaining attempt allowance before each pass.
  Include failures in that allowance, keep confirmed spend separate, and
  test both exhaustion and one remaining call with a failing transport.
- Build-time validity without runtime enforcement is a P01/P10 variant. A
  proof, benchmark, or offline validator is not runtime authority until the
  runtime path consumes it and fails closed when it is absent or failing.
- P02/P10/P38. Does the proposed change reach the calculation, or does only
  its identifier survive? Compare a no-op and opposing interventions on the
  same baseline with a known response. A saved draft can retain its exact
  inputs without an estimate. Check capability discovery, graphs, exports and
  a matching cached response. A built-in sensitivity example cannot supply
  the missing execution for a different proposal.
- P02/P08/P09. If a worker finishes on a retired input after the correction
  was acknowledged, can its first result become current? Distinguish delivery
  to existing readers from a continuing restriction on the selected input.
  Check the restriction under the same owner before registering another reader.
  Reverse the arrival order, restart, and retry twice. Compare the recorded
  transitions and current head with a corrected sibling, a different selected
  view and another owner. Include the case with no readers at first delivery.
- P01/P02 also have a temporal handshake: can evidence created **after** its
  bound source exists enter the current lifecycle, or does the producer persist
  a new result while every current reader keeps the old head? Exercise source
  production, later evidence receipt and current consumption in that order.
  Extend the existing intake and conditionally append the new head; a fixture
  that knows the future source hash does not prove this bridge. Diagnostic:
  `docs/superpowers/journals/gy-phase5-evidence/pa1/independent-review.md`, PA1-R01.
- P27 is the net-new sibling of P06 and P12. P06 covers drift toward a
  deprecated compatibility path; P12 covers producers that do not coordinate;
  P27 covers building a *fresh* type/engine/gate beside a live canonical owner
  instead of extending it. Slice/plan identity (`gy_*`) is not a module
  boundary.
- P28 extends P06's sunset discipline from compatibility shims to whole-approach
  replacement: when the new path lands, the predecessor must be deleted or
  guarded and the default flipped, not left as the reachable default.
- P29 is the evidence-artifact dual of the build-time note. A proof is authority
  only when it is *emitted by* the run it claims and the validator *recomputes*
  it from live code/artifacts. A hand-authored proof packet, or a closure metric
  computed on a strawman fixture corpus, reproduces the very `authorial-refs`
  laundering it is meant to prevent.
- P30 is the upstream enabler of P27 (and so of P28). A module named for its plan
  (`gy_loop.py`) hides its function, so the owner-first grep misses it and the next
  plan re-implements `workspace_loop` again beside it. Naming by function is the
  cheapest structural defense against parallel re-implementation: it makes the
  existing owner self-evident, so reuse/extension becomes the path of least
  resistance. The fix is not cosmetic — it changes which file the next implementer
  opens first.
- P31/P32/P33 came from the GY-G composition saga (~7 NO-GO rounds). They are the
  meta-lessons: each round flipped the named probe (P33) but a sibling consumer of the
  same class reopened it (P31), because the gate trusted a ref by form rather than
  resolving it (P32). The break-the-cycle move is always the same: turn the instance fix
  into one structural invariant (single intake + single emission), admit evidence only by
  resolve+content-bind+verifier-provenance, and self-generate adversarial variants before
  declaring done. P34 is the partner: do not let an excluded "honest/unrelated" failure
  close the loop without a completed isolation.
- P35 and P36 are **research/review-process** patterns, added 2026-08-04 from the
  INT-R1/R9/R10 wave. They look similar and are not: they have different causes and
  different closure moves, which is why they are two rows.
  **P35 is about denominators.** Three orientation packs in that wave asserted set-level facts
  measured from one sampled member — an enum said to have 14 members had 15 (a truncated
  `grep -A 16` cut the last one), a field said to be uniformly null was null in 11 of 15
  manifests, and an authority label read off one file was three labels across fifteen.
  Every instance came from generalizing a sample. The fix is mechanical: walk the whole set
  with a script and print the denominator.
  **P36 is about warrant.** An independent audit correctly established that the ledger has no
  cross-scope composition. In explaining *why* that mattered, it wrote in passing that three
  scopes each open "with a fresh δ" — an aside, not a finding, and arithmetically wrong: it
  conflates a scope's root budget with what a check allocates under a telescoping schedule.
  Three downstream documents, including this project's own gap register, adopted the aside as
  established, and the chain reached four substantive documents before a later audit
  enumerated the live registry and refuted it. No enumeration would have caught this, because
  the failure was not a denominator — it was inherited warrant. The fix is to cite the finding
  by ID and recompute arithmetic from the pinned owner.
  **Corollary, learned when correcting that chain:** repairing the narrative is not repairing
  the binding. A correction that fixes the prose but leaves `bound_*` frontmatter keys, YAML
  headers, or ID references pointing at the superseded artifact has not landed. Follow the
  correction by grepping the KEY, not by reading for what sounds stale.
  **Index rider, added 2026-08-08 from the OPS-R14/PAO-R36/PAO-R4/S0-GAP-02 audit wave.** Two
  independent audits applied P35 correctly to their ZERO claims — refusing to convert a connector's
  empty result into a proved absence — and then converted that same connector's candidate set into a
  complete denominator for their POSITIVE counts. Both were wrong. A complete tree walk at the pin
  gives lowercase `supersede` = 48 files / 215 matching lines / 260 occurrences (reported 47/203/246,
  and the original commission's 48 was right) and `legal_hold` = 2 / 7 / 8 (reported 2/4/5). The
  connector had returned 49 candidates where the tree holds 50; the two uppercase-only exclusions the
  audit made were themselves correct, so the arithmetic was sound on an incomplete set. P35 is
  symmetric: an index establishes neither a zero nor a positive.
  **Holder rider, added 2026-08-17 from the wave-4 consolidation — P35 composed with P37.** A complete
  walk settles the number; it does not settle *who may cite it*. Four wave-4 packages carried census
  results their own environment could not execute, and two families of overclaim survived into terminal
  text ("settled true zeroes from a complete walk"; "settled because the architect supplied a walk").
  Beyond the two denominators, a set-level record must therefore also name **the party that executed
  the walk** and carry the P37 label **relative to the holder making the present claim**. The same
  numeric tuple is legitimately `recomputed` for the holder that ran it and `institutionally_supplied`
  for one that did not — and **an `institutionally_supplied` census cannot settle a zero**. The facts
  were never in doubt in that wave; the attribution was, so the repair is to name the executing party,
  never to strip the numbers. All thirteen wave-4 tokens reproduce exactly at the pin in both
  denominators, with positive and negative controls; a zero reported without a positive control is not
  a measurement, and two harness defects were caught that way before any figure was retained.
- P37 is the **OPS-R14/PAO-R36/PAO-R4/S0-GAP-02 wave's single cross-task result**, added 2026-08-08.
  Eleven blocking findings across four independent audits of four unrelated subjects reduced to one
  shape: the contract names a gate, and the predicate that gate turns on is supplied by declaration
  rather than constructed by the procedure. PAO-R4 made a firewall violation classifiable once the
  basis, denied-use set and material-contribution counterfactual are trusted, without making their
  completeness decidable. S0-GAP-02 permitted a shared substrate `N ∪ B` without proving
  answer-neutrality, and defined `Compatible(x,y)` over an unbounded predicate language where a
  syntactically valid bundle (`event_count >= 0` as the mandatory positive, an unsatisfiable
  mandatory negative) accepts every trace. PAO-R36 made `Complete(R)` a precondition for appending a
  record that `R` contains, and left the predicate deciding whether a member needs a synchronous
  receipt mutable after the transaction began. OPS-R14 checked the fail-closed consequence of an
  expired dependency without measuring that the expiry event was ever delivered. None is a defect of
  care; each package is strong. The common cause is that the band lens had been applied to
  statements and never to the predicates of gates.
  **Fixed-point corollary, added 2026-08-17 from the wave-4 consolidation — the wave's second result,
  and it came out of the repairs rather than the research.** *Every repair that preserves a positive by
  adding a condition creates a new gate predicate, which must itself be classified. There is no fixed
  point until the condition is constructed at the level of the property it names.* Two packages reached
  this independently. OPS-R14 split a falsifier so that a positive survived behind "an independently
  reconciled **non-producing** authoritative record", then established non-producing character by
  comparing instrument bytes and receipts — a successor-controlled record agrees perfectly and takes
  the positive. S0-GAP-02 added `machine_observed`, whose positive eligibility turns on a *declared*
  frozen scope and second observer. Both moved the unconstructed premise one level down and left the
  positive alive. The diagnostic is a class check, not a quality check: content agreement can never
  establish provenance, so no amount of strengthening the comparison closes it — when the added
  condition names a different **measurement class** than the evidence constructs, withdraw the positive
  rather than commissioning another round. This retro-explains the GY-G saga's ~7 NO-GO rounds
  (P31/P32/P33): each round satisfied the named condition and a sibling reopened the class.
  Closure signal for any added condition: assign one registered label, name the evidence source and the
  non-producing observer, construct the property rather than its marker, and falsify the condition while
  keeping its declaration intact.
  **The five labels are fixed; refinements are sub-annotations.** S0-GAP-02 proposed a six-way
  vocabulary (`machine_observed`, `attested`, `institutionally_accepted` beside the registered five) and
  its verifier correctly showed the refinement does not widen the non-positive set. It is still not
  adoptable as *labels*: `machine_observed` is positive-eligible only conditionally — a subtype of
  `recomputed`, **or** `independently_reconciled` when retained by a second non-producing observer, with
  bare producer telemetry mapping to `not_established` — and a gate must answer positive-eligibility by
  fixed lookup, never by evaluating a declared condition (which is this row, one level down). Record
  the three genuine distinctions as **required sub-annotations on the registered class**: they qualify
  the evidence, are carried beside the label, and never alter positive-eligibility.

- P38 is **P37 seen from the consumer's end rather than the producer's**, and the two are kept apart
  deliberately. P37 asks *who supplied the predicate* — a declared premise the gate cannot recompute.
  P38 asks *what the implementation actually turns on* — a stand-in the gate can compute perfectly and
  which is simply not the property. A P37 gate is green because someone said so; a P38 gate is green
  because it measured the wrong thing correctly. **Why it recurs:** the proxy is almost always what is
  already computable at the gate's call site — an exit code the harness already has, a field name
  already in hand, a line number the AST already emits, a diff the tooling already produces —
  while constructing the real predicate needs context the call site does not yet carry.
  Four measured instances are catalogued in `docs/plans/active/layer3-slices/GY-engine-subordination.md`
  §3.5.14, with two further applications at that plan's hash owner and its run-directory
  address-versus-identity class, and one in the Atlas plan's Execution Doctrine.
  **Corollary for architect and reviewer instructions.** A stop rule keyed to a number, a list, or a
  directory *the architect supplied* is a proxy gate by construction: key stop rules to the property
  ("stop if something changed that the named mechanism does not explain"), never to the architect's
  arithmetic. Five stops in the `GY-DEFC-3` family were caused this way. The wave-4 consolidation added
  four more, all architect-side and all caught by agents rather than by the architect: a 40-character
  commit SHA extended by hand from a 9-character prefix (a prefix is a proxy for an identity — resolve
  it, never complete it); disposition *occurrences* counted as ledger *rows*, where every summary
  exceeded that package's own finding total; a line-anchored `^field:` regex matching inside a fenced
  block where a document **quoted** a field rather than declaring it; and a frequency table stated
  without its measure, which moved materially once fenced blocks were excluded. The cheap general
  defence is the **denominator check**: before reporting a count, confirm it sums to a total the
  document already states.
  **Input/scope corollary:** removing an artifact's discriminator must not turn
  a supplied malformed artifact into absence and activate a permissive default.
  Determine supplied-input presence before schema validation, and carry its
  refusal through selection and replay. Likewise, an uncertain dependency must
  retain its declared identity in the consumer's scope: deleting the association
  can make an all-confirmed test vacuously green. Run the actual downstream
  consumer after each mutation. Diagnostics: S3-CC01 in
  `docs/superpowers/journals/gy-phase5-evidence/s3/credal-consumer-audit.md`
  and S3-RV01 in that directory's `independent-review.md`.

**`P39` is an architect-side pattern, and its signature is a histogram, not an incident.** One
cluster overrunning its cap is an estimate; sixteen clusters overrunning by **exactly one** is a
systematic omission applied sixteen times. Before treating a cap overrun as scope creep, plot the
deltas across the whole set: a mode at `+1` means the budget forgot a mandatory companion, and
raising each cap by one, cluster by cluster, pays the same correction repeatedly instead of once.
The cost is not administrative. A `DS5-C18b-R1` candidate that had closed a `P33` variant — a
scoped provider key built by raw NUL concatenation, so two legal tenant/user tuples collide — plus
four hostile-boundary cases, at `32/32` focused green with typecheck, lint, build and architecture
checks green, was preserved and **forward-reverted** because closing it required updating two tests
that pinned a stale constant. A tenant-isolation repair was withdrawn to satisfy a number.

**`P41`'s two directions cost differently, and the cheaper-looking one is worse.** Stopping on an
inherited red wastes a session and is visible immediately. Exporting your own breakage as another
team's debt is invisible, survives into the handoff record, and is discovered — if ever — by the
team that receives it. A closure record is exactly where this lands, because a closure is the claim
that nothing is outstanding; attributing your own red to someone else converts that claim into a
false one while every individual receipt in it stays true.

- P40 cached-producer discriminator: does a reused graph/report still return the old
  admission result when current alignment/source semantics change but graph bytes stay
  equal? Compare the complete producer basis and persisted result bodies, and recompute
  operational query caches from current sources. Graph equality or a cached certificate
  status alone is a proxy; retain unsupported-profile refusal and run the same-graph,
  changed-basis negative through the actual fresh consumer.

## Grounding Anchors

These are navigation hints, not complete examples. Keep long analysis in ADRs,
plans, or backlog docs.

| Pattern | Useful anchors |
| --- | --- |
| P01 | `src/polisyos/scientist/governance/continuous/monitors.py`, `src/polisyos/ddm/integration/monitor.py` |
| P02 | `src/polisyos/scientist/evidence/claims/models.py`, `src/polisyos/ir/analytics/*`, `src/polisyos/runtime/quality/semantic_binding.py` |
| P03 | `src/polisyos/core/contracts/runtime.py`, `src/polisyos/runtime/http/services/control/response_shapes.py`, `packages/runtime-api-client/` |
| P04 | `src/polisyos/runtime/quality/scorecard.py`, `approval.py`, `phase_barriers.py`, `src/polisyos/scientist/validation/claim_support.py` |
| P05 | `src/polisyos/runtime/quality/authority.py`, `projection_semantics.py`, `public_export.py`, `authority_reconciliation.py` |
| P06 | `architecture/shims.toml`, `src/polisyos/scientist/evidence/compatibility.py`, `src/polisyos/scientist/methods/_compat.py` |
| P07 | `src/polisyos/runtime/quality/schema_compat.py`, `architecture/production_quality/schema_compatibility.toml`, `src/polisyos/scientist/methods/research_dag/replay.py` |
| P08 | `src/polisyos/runtime/http/services/temporal.py`, `src/polisyos/core/contracts/runtime.py`, `src/polisyos/ir/governance/temporal_logic.py` |
| P09 | `src/polisyos/scientist/validation/decision_validity.py`, `src/polisyos/runtime/quality/effective_mode.py`, `src/polisyos/runtime/quality/scorecard.py` |
| P10 | `src/polisyos/core/audit/verifier.py`, `src/polisyos/scientist/validation/citation_faithfulness.py`, `tests/fixtures/production_quality/` |
| P11 | `src/polisyos/scientist/orchestration/memory/failure_lessons.py`, `src/polisyos/scientist/methods/search/lessons.py` |
| P12 | `src/polisyos/runtime/quality/semantic_binding.py`, `src/polisyos/scientist/cross_graph/compiler.py`, `src/polisyos/scientist/cross_graph/conflict.py` |
| P13 | `src/polisyos/runtime/quality/formal_invariants.py`, `src/polisyos/runtime/quality/invariants.py`, `src/polisyos/runtime/quality/scorecard.py` |
| P14 | `src/polisyos/foundry/methods/consensus.py`, `src/polisyos/foundry/methods/equivalence/`, `src/polisyos/scholar/search/models.py` |
| P15 | `src/polisyos/scientist/policy_design/adversary.py`, `src/polisyos/runtime/quality/prompt_tool_ledger.py`, `src/polisyos/scientist/publishing/publisher.py` |
| P16 | `src/polisyos/runtime/quality/capability_white_space.py`, `src/polisyos/scholar/_impl/evidence.py`, `src/polisyos/calibration/` |
| P17 | `src/polisyos/foundry/coupling/des_kernel.py`, `src/polisyos/foundry/methods/catalog/causal/dynamic_graph_dscm.py`, `src/polisyos/pdc/` |
| P18 | `src/polisyos/runtime/quality/semantic_binding.py`, `src/polisyos/fabric/claims/`, `src/polisyos/data_forge/` |
| P19 | `src/polisyos/runtime/quality/concept_spine.py`, `src/polisyos/fabric/entity_resolution/`, `src/polisyos/ir/world/` |
| P20 | `src/polisyos/foundry/welfare/social_weight_provenance.py`, `src/polisyos/participation_requirement/` |
| P21 | `src/polisyos/participation_requirement/`, `src/polisyos/scientist/governance/`, `src/polisyos/runtime/quality/approval.py` |
| P22 | `src/polisyos/participation_requirement/`, `src/polisyos/lex/`, `src/polisyos/scientist/governance/` |
| P23 | `src/polisyos/runtime/quality/case_lifecycle.py`, `src/polisyos/runtime/quality/cost_gate.py`, `src/polisyos/scientist/policy_design/` |
| P24 | `src/polisyos/foundry/methods/catalog/causal/strategic.py`, `src/polisyos/foundry/methods/catalog/causal/policy_learning.py`, `src/polisyos/scientist/feedback/` |
| P25 | `src/polisyos/scientist/methods/search/`, `src/polisyos/scientist/agent/drafter_multipass.py`, `src/polisyos/runtime/quality/capability_ratchet.py` |
| P26 | `src/polisyos/runtime/quality/human_review.py`, `src/polisyos/runtime/quality/approval.py`, `src/polisyos/scientist/governance/` |
| P27 | `src/polisyos/runtime/quality/workspace/loop.py` remains too broad; guardrails now require `WorkspaceSearchLedger` to extend canonical `SearchLedger`, GY acquisition to call `runtime/quality/acquisition_planner.py`, the Slice-0 catalog to use `data_forge/read_api/catalog.py`, and `workspace/spine_repair_gates.py` lex checks to delegate to `scientist/policy_design/search.py` |
| P28 | `src/polisyos/scientist/policy_design/search.py` now defaults `require_explicit_parameter_bounds=True`; legacy inferred bounds must be explicit compatibility/test posture, with remaining strangle anchors in `architecture/shims.toml` and `architecture/policy_design_case/layer3_g1_hardcode_strangle_delta.json` |
| P29 | `architecture/policy_design_case/layer3_gy_production_loop_run_proofs.json` is recomputed by `tools/quality/validation/check_layer3_gy_loop_artifacts.py --check`; remaining representative-substrate risk lives in `architecture/policy_design_case/layer3_gy_semantic_benchmark.json` until F4/F7 run on a real corpus |
| P30 | `src/polisyos/runtime/quality/workspace/loop.py`, `workspace/foundry_consumption.py`, `workspace/agent_proposal_bridge.py`, `workspace/scientist_node_adapters.py`, `proving_ground/bounded_request_agent.py`, `adapter_contracts.py`, `semantic_binding.py`, `data_forge_binding.py`; the 124-file `src/polisyos/runtime/quality/` namespace |
| P31/P32/P33 | `src/polisyos/runtime/quality/design_axes/coupling_composition.py` (GY-G: `resolve_bind_verify` single intake, the `verified_evidence` collection, and the single authority-emission chokepoint + guard) vs the per-site patches that kept reopening on the next consumer (consistency -> P14 -> cert -> emergent grounding -> SubDesignContract port intake); `src/polisyos/pdc/_impl/gy_waist.py` `assert_ring2_verifier_provenance` (Phase-0 boundary check the composition gate must reuse) |
| P34 | the GY-G G5 exclusion (`layer3_proving_ground_conversion.py` no-governed-input terminal — asserted honest, was laundering blocked-as-conversion) and the canary/public-export exclusion (`runtime/quality/public_export.py` dirty worktree — only confirmed unrelated after a completed stash isolation) |
| P35 | `src/polisyos/pdc/_impl/gy_waist.py` `PromotionObligationClass` (15 members, reported as 14 from a truncated `grep -A 16`); the fifteen INT-R9 manifests (`calibration_round_id` null in 11 of 15, not all; `authority_level` = 5 production / 6 governed / 4 research, not one value); `architecture/production_quality/confidence_ledger.toml` (13 instruments vs 5 proof profiles, conflated in one orientation); the index rider — `supersede` 48/215/260 and `legal_hold` 2/7/8 over `policy-engine/src` at `1a7a2d05e`, against connector-derived 47/203/246 and 2/4/5 in two wave-4 audits, and `benchmark`/`evaluator`/`oracle` = 183/80/44 Python-only vs 197/85/44 all-source (a correct number with an unstated file-type denominator) |
| P37 | the wave-4 audit branches `research/{ops-r14,pao-r36,pao-r4,s0-gap-02}-independent-audit` (registers `PAO-R4-III-002`, `S0-GAP-02-III-001`/`-VI-001`, `PAO-R36-III-002`/`-III-003`, `OPS-R14-V-001`); the ratified band lens it instantiates at `docs/system-design-decisions/stage0-custody-kernel-ratification.md:46-88,164-176` (`S0-K06`); the runtime analogue is P32's resolve-bind-verify intake — P32 governs a REFERENCE offered as evidence, P37 governs the PREDICATE the gate itself turns on |
| P38 | `docs/plans/active/layer3-slices/GY-engine-subordination.md` §3.5.14 (the four-instance table: exit code as completion `GY-DI4`; field *name* as non-decisiveness `GY-DEF14`; `file:line` as construct identity `DS5-LINE-ADDRESS-01`; mechanism-byte rounds as proof of wrong design, the DS5 two-fix breaker), plus that plan's hash owner and run-directory address-versus-identity class, and the Atlas plan Execution Doctrine; the architect-side instances are recorded in the P38 note above |
| P39 | the DS5 audited writer set (25 rows; **16** miss their declared cap by exactly `+1`, 2 by `+2`, 1 by `+3`, 1 by `+7`, and only the three `C13a` variants sit at `0`), and the `DS5-C17b` stop record naming the mechanism outright — the binding instruction requires each new terminal duration and recomputed ceiling in the plan, "making it an unavoidable eleventh path" |
| P40 | four measured ladders, one of them stopped: `DS6-C18` compositor stability across **four** mechanisms (sampled quiet window, event-driven gate, prototype instrumentation, transaction gate) before the whole ladder was refused; `DS6-C10-R1` runner provenance across **three** (unbound entry, forgeable sibling consumer, unbound transitive chunks) before the two-round breaker fired; `DS5-C17b-R2` site-to-owner binding across **three** (file join, module join, intra-function borrow); and the counter-example `DS6-C10-R2`, where the bucket rule was handed to the reviewers in advance — one intake finding consumed a round, two findings of the already-declared runner-closure class consumed none and folded into the limitation, and the cluster landed |
| P41 | both directions measured in one week. INHERITED read as blocking: the architecture guardrail whose stdout hashes `73b53d0a…` was reproduced **byte-identically by three unrelated lanes** — `GY-DEFC-8`, `GY-DEFC-9` and `DS5-C20` — while two GY lanes passed it as a declared known negative and `DS5-C20` stopped on it as absolute, the same red with two opposite dispositions and no standing rule. OWN read as inherited: `DS5-C20` replayed its carried frontend debts against the cluster entry base `700e3aa14` rather than the slice base `c1a89b6cf`, so a Storybook failure whose own diagnosis names `C18b` — a DS5 cluster that changed `FeatureFlagProvider` without changing the decorator mounting it — was recorded as `team-frontend` debt, alongside 61 locale failures in a surface DS5 changed in four paths |
| P36 | the `3δ` chain: the INT-R9 independent audit's aside about "a fresh δ" propagated into `docs/plans/active/layer3-slices/GY-engine-subordination.md` (GY-GAP2, Rev 23), the original INT-R10 research and its fixture, and the INT-R9 amendment summary, before the INT-R10 audit enumerated `confidence_ledger.py`'s Basel-square allocation and refuted it (corrected in Rev 24); the incomplete-rebinding corollary is the `bound_int_r10_commit` key surviving in five INT-R9 frontmatters plus a YAML header after the narrative was corrected (closed in `65b0beb72`) |

## Repair Priority

1. Fix authority, status, and soft-gate ambiguity first: `P05`, `P04`, `P09`.
2. Prevent LLM or projection content from laundering into authority: `P15`, `P05`, `P10`.
3. Make capability real on its canonical owner — named by function so the owner is discoverable, with the predecessor strangled and a representative substrate: `P01`, `P02`, `P27`, `P28`, `P29`, `P30`.
3a. For any authority/promotion/Ring-2 decision: close the class with one structural invariant, admit evidence only by resolve+content-bind+verifier-provenance, test the property not the probe, and finish isolation before excluding a failure: `P31`, `P32`, `P33`, `P34`.
4. Expose what the system knows to external audiences: `P03`.
5. Protect replay and reproducibility with rule and time semantics: `P07`, `P08`.
6. Preserve evidence strength truthfulness: `P14`.
7. Protect universal-design axis declarations, composition, search, and delegation: `P16` through `P26`.
8. Run complexity audits continuously so repairs do not add ceremonial load: `P13`.
9. Before a gate, census, or research claim is accepted: measure the whole set and name both
   denominators and the executing party (`P35`), cite the finding by ID rather than the prose around it
   (`P36`), classify what the gate turns on and fail closed on a declared premise (`P37`), and name one
   case where the implementation and the property diverge (`P38`). `P35`–`P38` govern review and
   research artifacts as much as code; `P37`/`P38` are the producer-side and consumer-side halves of the
   same failure and are checked together.

## Maintenance Rules

- P35/P38 instrument rule: every absence verdict carries actual input operations, selection boundaries and named `unresolved_by_construction` classes. Follow [the author contract](../how-to/author-measurement-instruments.md); prove outside-selector evidence stays unresolved and the original failure still fails. Register cells are tokenized before column roles are assigned.

- Candidate replay context (`P29`/`P32`/`P38`): did the deciding checker use the canonical
  configuration anchor, working directory, and logical source identity, and which bytes did its
  executing loader compile? Bind those facts together. Physical RAW filenames can select different
  per-file rules; `module.__file__` can be canonicalized by an overlay loader. Retain the original
  deciding outputs and correct a mistaken context through a separate, source-qualified receipt.
  See [candidate replay context](../how-to/author-measurement-instruments.md#candidate-replay-context).

- Do not add a new enum, gate, artifact family, or public projection without checking P01, P03, P04, P05, P09, P10, and P13.
- Before writing a mechanism, every decision document must name its non-test production caller and runnable terminus, or the named caller task and reason for deferral (P01/P02). An import, a test caller, or another uninvoked helper does not close the chain. For mechanism deltas run `python -m polisyos.runtime.quality.production_invocation --base <lane-base> --receipt <gitignored-raw-path>`; its source-derived static paths are diagnostics, while a wired claim additionally requires a real run, persisted readback and an unchanged-negative call-removal probe.
- Do not create a new module, type, engine, gate, planner, or fixture under a slice/plan name without checking P27: confirm no canonical owner already holds the concept, and prefer extending the owner over a parallel file.
- Do not name a new module, file, or public symbol after the plan/slice/wave that created it (P30): name it by the capability it owns. If a provenance prefix is unavoidable, the module docstring must point to the canonical owner and related modules.
- Do not land a replacement, repair, or "subordinate the engine" change without checking P28: in the same change, delete or guard the superseded path and flip the default to the corrected one; a default-off fix or a zero-deletion replacement has not migrated.
- Do not commit a proof, benchmark, capability, or closure artifact without checking P29: it must be emitted by the real run, recomputed by its validator from live code/artifacts, and measured on a representative substrate (or marked `surface_out_of_scope`); confirm the drift/self-check itself fails on a corrupted artifact.
- Do not fix an authority/promotion/gate/admission defect site-by-site without checking P31/P32: close the whole class with one structural invariant (single intake + single emission), admit evidence only by resolve+content-bind+verifier-provenance (never presence/shape/keyword/self-attestation), and grep that every sibling consumer/intake routes through it.
- Do not declare a fix done by passing the named probe without checking P33/P34: fix the property and self-generate adversarial variants (synonym, malformed, present-but-fake, sibling consumer); do not exclude a failing test as "honest/unrelated" without a completed revert/stash isolation.
- Do not state a set-level fact — a count, a distribution, a "the field is always X" — in a context pack, orientation, audit, review, or plan annotation without checking P35: derive it from a script that walks the complete set, and quote both the path denominator and the file-type denominator alongside the fact. A search index, connector result, or ranked query settles nothing — not a zero, and not a positive count.
- Do not specify a gate, admission rule, completeness assertion, effective/authority boundary, falsifier, or firewall predicate without checking P37: classify every predicate it depends on as `recomputed`, `independently_reconciled`, `consumer_asserted`, `institutionally_supplied`, or `not_established`, freeze that label at admission, and make the gate fail closed or degrade its claim whenever the decisive predicate is one of the last three. Run the falsify-the-declaration probe before calling the gate designed.
- Do not write or accept a gate, breaker, admission rule, or stop rule — in code or in a plan — without
  checking P38: state the property, state what the implementation turns on, and name one case where
  they diverge. If the divergent case cannot be eliminated, record it as a declared bounded limitation;
  never leave it implicit. Check P38 together with P37: they are the consumer-side and producer-side
  halves of one failure.
- Issued-artifact identity and review-output custody (`P30`/`P35`/`P40`; see
  `P38`'s address-versus-identity boundary): a path is a locator, not a version.
  The issuing owner publishes one final artifact version atomically, stops writes,
  reads back the published bytes, and records the artifact role, issuing owner,
  version, canonical path, and SHA-256. The independent reviewer re-reads those
  bytes and binds its report to that exact identity. Any later byte change creates
  a new identity: the prior review remains valid only for its original bytes and
  cannot be cited for the new version until those bytes are reviewed. Before
  writing, assign each reviewer a unique output path keyed by reviewer and
  input-artifact identity; reject a shared or already-leased generic destination.
  If prior bytes are unavailable, retain the known hash and mark the bytes
  unavailable—never reconstruct them or claim restoration. Preserve available
  irrecomputable receipts; cite tracked source by `path@sha` instead of copying it.
  Falsifier: overwrite an issued artifact at its old path without rebinding the
  report, or offer the same destination to a second reviewer; if the stale report
  still passes for the new bytes or either output is lost, the procedure still
  treats a locator as identity.

- Do not label a capability chain that does not exist as `contract_only` merely because a contract,
  research package, or plan section describes it: if no admitted prerequisite chain and no appointed
  owner exist, the honest label is `absent/unallocated`, and the missing prerequisite is named.
- Do not rely on a statement from an authoritative document without checking P36: name the finding ID it is, or reproduce it from the pinned owner. When correcting an inherited claim, grep the binding key and fix every dependent reference, not only the prose that reads wrong.
- Do not touch compatibility roots or imports without checking P06.
- Do not change admissibility, taxonomy, claim-support, or closeout logic without checking P04, P07, P08, and P10.
- Do not change monitoring, DDM, invalidation, reissue, or calibration behavior without checking P01, P02, P07, P08, and P09.
- Do not change evidence producers or cross-graph compilation without checking P02, P08, P11, P12, and P14.
- P12 receipt joins: derive consumer schema identity from the canonical producer owner; prove a real owner-produced readback and an otherwise-identical wrong-schema refusal. A namespace alias accepted only by one side is handshake drift, not compatibility.
- Do not change LLM formulation, critic, drafting, summarization, or tool-repair behavior without checking P05, P10, P13, and P15.
- Do not change universal policy-design axes, regime classification, decomposition, value choices, capacity, mandate, stakes, strategic-response modeling, design search, or delegation without checking P16 through P26.

## Pattern Lifecycle

- Add a pattern only when it is recurring, systemic, and not already covered by
  an existing row.
- A pattern can graduate to a historical section only after no new instances
  have been recorded for at least six months and an active maintenance rule or
  automated guard prevents recurrence.
- Graduated patterns keep their IDs for archaeological references; new
  patterns use the next available ID.
- If a pattern starts creating ceremonial load, check P13 before expanding it.

## Capability Ratchet

Use the missing-state labels as a maturity metric in implementation plans,
backlogs, and PR summaries. A useful periodic snapshot is:

```text
capability_claims_total:
implemented:
contract_only:
producer_missing:
artifact_missing:
bridge_missing:
consumer_missing:
verification_missing:
implemented_but_not_orchestrated:
surface_missing:
surface_out_of_scope:
semantic_test_missing:
```

The ratchet is directional: over time, capability claims should move from
missing-state labels toward `implemented`, or be explicitly scoped out. New
work should not increase `contract_only`, `bridge_missing`, or
`semantic_test_missing` without a named follow-up owner.

W1.A makes this executable through
`architecture/policy_design_case/capability_reality_report.json` and
`tools/quality/validation/check_policy_design_case_capability_ratchet.py`. The
report includes debt points, purpose multipliers, readiness bands, and
burn-down templates; a red readiness band is acceptable when the report is
honest and owned, but the affected capability still cannot be called
implemented.

### P02 installed default consumer discriminator (E02 F)

- P02 installed-default discriminator: does an actual neutral installed consumer read the curated default metadata, or only import its module/use an explicit custom path? Bind all finite catalog resources from original tracked bytes through sdist and wheel, route every default owner through one resolver, and reject CWD or neighboring-checkout substitutions. Retain declared absence/parse fallback semantics separately: an empty fallback is not evidence that the supported installed default was supplied. Packaging file counts without these consumer calls miss this class.

### P38 instance: Ruff results depend on the complete candidate topology (2026-10-17)

**Property.** Ruff import ordering is valid for the final candidate files in the final physical repository/package layout.

**What the earlier check measured.** Candidate file bytes were checked through Ruff stdin with the intended workspace config and logical filenames, before the complete candidate topology was present. That check did not reproduce filesystem-based first-party package discovery.

**Divergent case.** Once `tests/_helpers/candidate_cycle_source_profile.py` existed in the adopted tree, Ruff classified `tests._helpers` as first-party. The same frozen R4 bytes for `tests/unit/runtime/quality/test_cycle_substrate.py` and `tests/unit/runtime/quality/test_recursive_generation_cycle.py` then produced 2 and 5 `I001` findings (7 total). The earlier R4 record had 0. This is a topology-input omission, not a cwd/config mismatch.

**Closure.** Sort those seven local import blocks, then run Ruff check and format against the complete final file set in its physical topology. When candidate additions/removals can affect package or module discovery, repeat the gate after composing that topology. Do not mask the result with a global import-order override.

**Diagnostic question.** Did Ruff actually parse every intended source with the
product configuration and canonical logical filename? An ignored scratch path
or zero-file selection can exit successfully without checking the intended bytes.
**Closure move.** Enumerate the intended sources and bind each input's bytes,
logical filename, working directory, and product `ruff.toml` configuration
(including its generated extension) to its result. Use explicit stdin for scratch
bytes; treat skips or zero checked files as no evidence, and repeat the check
against the composed physical topology when package discovery can affect it.

**Scope.** This is the same P38 proxy-gate class, not a new class or a P40 repair ladder. The seven-block style delta is independently reviewed and the full 20-file canonical Ruff check/format receipts pass. Runtime tests remain unrun; this note makes no runtime or N4 closure claim.

### P30/P38 instance: source snapshots sharing writable inodes (2026-10-17)

**Diagnostic question.** Can a source write change an independently issued snapshot through a hardlink? A distinct pathname and a previously recorded hash do not establish independent custody.

**Divergent case.** An in-place candidate write changed 45 canonical file objects and their 302 RAW source/config aliases. The scoped inode reconciliation accounted for all 347 link names. No deciding-output alias was in that set; the original source bytes remain available in exact Git objects. The former RAW snapshot locators require a provenance corrigendum before reuse. See the [bounded incident and evidence](https://github.com/DenisKopylov/polisyos/blob/d078c47a25c2655fd6a524d28e18f9c3beafd8e0/policy-engine/docs/research/e02-cloud-test-plan/implementation-handoffs/LOCAL/native-hardlink-source-snapshot-corrigendum-20261017.json).

**Closure move.** Preserve the observed snapshots, bind comparisons to recoverable Git preimages, and use a source-write transport that separates file objects. Check the known alias hashes before and after application. The retained two-file hardlink probe requires changed source bytes and unchanged snapshot bytes; in-place writes fail that property. Do not silently rewrite old snapshots to reconstruct their former identity. This is the existing custody/proxy class, not a new capability or a formal finding closure.

### P38 instance: pytest selection includes the physical candidate path (2026-10-17)

**Property.** A focused replay must execute the intended test quantity on the actual candidate source, not a quantity changed by the evidence directory name.

**Divergent case.** `pytest -k 'baseline or main_ or inventory_admits'` matched all 66 ratchet cases under a RAW parent containing `baseline`, but selected 58 at the canonical module path. The same test bytes therefore had different selected quantities. The composed replay retained both the canonical 58-case selector and the full canonical 66-case run, with exact node IDs and JUnit counts; see the [source-bound reconciliation](https://github.com/DenisKopylov/polisyos/blob/d078c47a25c2655fd6a524d28e18f9c3beafd8e0/policy-engine/docs/research/e02-cloud-test-plan/implementation-handoffs/LOCAL/native-ratchet-composed-actual-and-selector-correction-20261017.json).

**Closure move.** Bind explicit canonical node IDs or run the full bounded module; retain the full selected IDs and result counts. A function-name filter alone is not a scope proof because pytest matches ancestor node IDs too. This is the existing P38 candidate-context class. It changes no ratchet floor, baseline, issuer decision or formal closure.

### P38 instance: an empty Ruff target list becomes directory discovery (2026-10-21)

**Property.** A candidate rewrite acts only on an explicit, admitted source set.

**Divergent case.** A path-component filter selected zero files, but the caller
still ran `ruff check --fix` without a target. Ruff scanned its working directory
and rewrote an unrelated tracked import. A nonempty upstream source map did not
protect the final, filtered command.

**Closure move.** Validate the final selection at the subprocess boundary.
The internal `tools.devx.workspace.ruff_sources` helper rejects an empty set
before starting a child, content-binds every selected input, and gives Ruff one
stdin source plus an explicit `-` target. Rewrites return bytes without writing
source files. Its regression executes the original empty-argv behavior against
an unrelated synthetic file, then verifies the guarded path cannot touch it.
Final physical-topology checks remain required; this does not constrain arbitrary
shell commands that bypass the helper.

### P38 instance: a RAW pathname writes through a source symlink (2026-10-22)

**Diagnostic question.** Does the write boundary constrain the actual filesystem
objects reached by the process and its children, or only a pathname under RAW?
A RAW prefix does not establish physical isolation when a destination is a
symlink to canonical source.

**Closure move.** Preserve the observed bytes and resolve the write topology
before repair. Keep candidate write files physical, reject symlink destinations,
and confine author subprocess writes to their assigned physical scratch tree.
Exercise direct, symlink and child-process escapes on synthetic canaries: each
must fail without changing the outside bytes, while an allowed write succeeds.
A property-removed control must demonstrate the escaping writes. Keep canonical
application with its declared writer and source readback; scratch confinement
does not establish semantic correctness or publication authority. See the
[bounded recovery and local confinement receipt](https://github.com/DenisKopylov/polisyos/blob/d078c47a25c2655fd6a524d28e18f9c3beafd8e0/policy-engine/docs/research/e02-cloud-test-plan/implementation-handoffs/LOCAL/raw-write-confinement-incident-20261022.json).


### P38/P40 instance: raw model fields are not serialization semantics (2026-10-24)

**Diagnostic question.** Does a selected-owner write preserve the existing Core
serializer's observable bytes and exclusions for every accepted option carrier,
including native values and Pydantic models nested under `Any`? Copying a model's
raw fields is not an equivalent JSON projection: aliases, excluded fields,
registered serializers, extras, and private state can change the result.

**Divergent case.** A nested model in warning data uses a serialization alias and
an excluded field. Core's JSON projection emits the alias and omits the excluded
value; flattening its raw dictionary emits the internal name and the excluded
value instead. A shape-valid snapshot can therefore change manifest identity
and disclose data while its marker and field-presence checks remain green.

**Closure move.** Revalidate typed option fields against their existing owner
contract before JSON conversion. Preserve accepted native carrier semantics
until the trusted Core projection, then freeze that projection before callbacks
or store emission. Do not substitute caller duck-typed dump/copy methods or an
enumerated list of leaf exceptions. Compare direct and selected Core writes
through real CAS and fresh reads, including aliases/exclusions, registered model
serializers, legitimate extras/private state, supported sequences, and malformed
typed fields that must cause zero writes. Classify further variants as the same
context-fidelity class; widen the shared mechanism rather than patching each
warning or DTO. This pattern supplies no authority fact or finding closure.

### P38 instance: a digest is compared with a different output layer

**Diagnostic question.** Does the digest identify the exact file and producer
output being verified? A launcher receipt's `stdout_sha256` does not name a
nested command's separately captured stdout, even when both records use the
same field name. A neighboring receipt's hash does not identify its manifest.

**Closure move.** Retain the full path, producer layer, and stream for each
digest, and recompute it against that exact file. Verify launcher and child
streams independently: different hashes of different streams establish neither
a mutation nor a broken custody chain. When a hash was misattributed, preserve
both actual artifacts and append a precise correction. A mismatch against the
correct file remains `not_established`; never replace deciding output or infer
missing historical bytes from the neighboring artifact.


### P31/P32/P37/P40 instance: selected federation graph custody

Diagnostic: does every fresh consumer resolve the actual held selected parent or
leaf bytes, or does it replay a child-owned value/lineage map whose digest merely
binds the same declaration? A coherent newly selected child can retain a true
parent digest while changing the source-to-cell relation; rehashing the child does
not reconcile it to the parent. Resolve and replay the complete selected graph,
including effective rules and exact physical source occurrences, through the same
intake before emitting a relation.

Diagnostic: can an unmarked leaf adapter disclose whether its values had an
undisclosed derivation? It cannot infer erased history. Carry that input as a typed
limited candidate, preserve the limitation through every live/durable continuation,
and do not promote its tokens into verified original-source history. Exact selected
bytes and conditional software replay do not prove issuer authority or ancestry.

Diagnostic: do contributors, exclusions and null absence refer to the same physical
occurrence basis, or does one sibling summary collapse them to logical connector
IDs? Derive these projections from one selected cell basis so duplicate declarations
and nested carriers cannot erase which input supplied or failed to supply a value.

Diagnostic: does a writer enforce only the final encoded size after allocating the
projection/merge/manifest, and can it return a ref its own fresh reader refuses?
Use one finite pre-allocation and read/replay engineering profile for dimensions,
scalar/wire/member/manifest/aggregate bytes and actual row work. Conservative
admission may refuse a compressible result; that is a declared bounded limitation,
not permission to allocate first. Keep real mutation/restoration outputs and a
non-test production caller/readback before claiming the operational chain wired.

These are existing classes, not new pattern IDs or a FED closure decision. The
original B138–B145 occurrences and historical ledger dispositions remain the owners;
source proposals and static checks are not runtime or G acceptance evidence.

### P38 instance: formatted generated stubs can lose the typing ABI

The C60 four-output renderer passed genuine byte freshness and canonical Ruff
checks at its recorded source, while strict mypy 1.19.1 subsequently rejected
parse-only stubgen's annotated Enum attributes as zero-member Enums. The same
parse-only route drops explicit annotations on a module-level first parameter
named `cls`; excluding private callables also hides an ABI used by real consumers.
Formatting/freshness and semantic typing are distinct properties. A valid Python
stub with all member names present can still expose no enum members to a type
consumer. This is an existing P38 proxy class, not a new status or authority rule.

The repair derives assignment-style members and values from actual runtime Enum
objects, retains typed private definitions, and restores explicit source
free-function annotations. The independent staged-byte oracle invokes the real
strict checker on the complete generated family and Enum/member/value consumers,
including literal values and an actual private callable. Removing semantic
preservation while keeping names, formatting and measurement markers must fail
that checker. A repair proposal or source review does not establish runtime PASS;
its real generator/type/removal checks remain separately bound evidence.

#### C60 provider-shadowing continuation of the same P38/P40 class

The first strict staged ABI run after the semantic-preservation repair found a
fifth physical method `.pyi`, `selection/registry.pyi`, outside the four-output
map. It shadowed the corrected `.py` and omitted the facade-required lifecycle
export. A full five-file census, not a sampled output map, exposed the boundary.
This is the same generated-ABI quantity mismatch, not a new per-symbol class.
Consolidate the canonical provider into the existing generator once, preserve its
useful source API, recompute the full physical `.pyi` ownership set, and type-check
all staged providers/facades plus actual exports and registry consumers together.
Historical four-output/fourteen-target receipts retain their original counts and
versions; they are not evidence for the widened five-output/fifteen-target profile.

### P38/P40 instance: federation JOIN resource key relation

Diagnostic: do cardinality and resource preflight, intermediate relation propagation, and materialization use the same equivalence over admitted keys? Tagged scalar bytes distinguish integer 1 from float 1.0 and positive from negative zero although numeric equality matches them; an outer JOIN can materialize two rows after preflight admitted one. Use one internal relation throughout, preserve exact carried keys, and test the real merge and allocation boundary against an independent row-occurrence oracle.

### P38/P40 instance: actual Python call identity and installed origins

**Diagnostic question.** Does the deciding PID observe the called code object and
independently bind it to the intended source, or merely compare a representation
that can change for the same code while suppressing paths that may contain the
actual first-party module? `C95-CANON-HASH-01` observed unstable marshal bytes for
the same code object. `C101-I1` identified a blanket environment exclusion that
would hide a `polisyos` call from an installed origin.

**Closure move.** Reuse the shared structural code-field witness, retain the real
called frame and independently compiled pinned source, and record each PID and
physical origin. Observe installed project-origin candidates before excluding
ordinary third-party paths; carry an installed origin as `not_established` until an
independent installation-to-source mapping is supplied. A structural fingerprint
is not semantic equivalence, institutional authority, or a complete execution
readset. Verify the actual call and source-removal behavior, not field markers.

**Class disposition.** `C95-CANON-HASH-01` was a new code-representation
stability class relative to the earlier C95 discrimination findings. `C101-I2`
is the same affected-consumer class for that stability finding; `C101-I1` is
the existing project-readset and installed-origin classification class.


### P38/P40 instance: a payload reader is not a universal source verifier

A JSON canonical-profile reader cannot verify a genuine binary NPZ state blob:
its producer deliberately emits no JSON canon declaration. Conversely, generic
CAS integrity does not provide schema-directed strict model validation for JSON.
Reusing a model constructor can coerce a numeric string that the actual strict
wire reader rejects. A shared status helper also cannot classify a failure if
the public node loads the provider through a legacy path before reaching it.

Diagnostic: does each real consumed media/contract use its existing content owner,
and does the public node classify a missing selector/view/blob before any dependent
evaluator or publication? Closure move: reuse Core strict JSON model adaptation,
media-neutral CAS integrity plus the actual binary decoder, and one selected-source
classification at the real consumer intake. Keep optional provider absence distinct
from an explicitly selected unavailable provider; legacy display is not qualified
evidence. The discriminator must run a genuine JSON+NPZ positive and actual-node
missing/corrupt inputs; cross-consumer observations must both be collected before
asserting a shared result. Source proposals and static checks are not runtime proof.

An optional model keyword is not a typed-consumer contract: a reference-only call
can silently discard the payload. Keep a required-model selected JSON entrypoint
and explicit raw/ref/binary boundaries; pair domain readers with their actual
producer schema/version owner. Walk the complete current caller set for routing,
then exercise real consumers. A helper invoked manually with a model does not
prove that a scalar node supplied that model. The caller census is navigation,
not a keyword/count acceptance gate.

A raw result exemption must not depend on JSON media: the same unqualified model
can be returned by a binary decoder. Derive the consumed raw projections from the
complete caller set, use one media-independent result owner, and bind metadata
exemptions to the actual selected ref/manifest. Preserve Core native value law and
actual binary bytes; refuse direct/nested domain DTOs and altered raw payloads.
Reuse the real NPZ positive for the decoder counterexample and property-removal
red, rather than introducing another optimizer fixture or codec.


### P38/P40 instance: a nullable model is not only a direct model

A sole non-null branch may be a Mapping/List/Tuple containing models. Skipping
all model-containing union arms leaves valid enum strings and tuple wire shapes
unadapted at terminal strict validation. Canonical byte conformance does not
prove that this typed adaptation ran. Diagnostic: expose the original typed error
before classifying it as a generic source mismatch. Closure move: recursively
use the existing owner for a nullable type with one non-null arm, preserve strict
terminal validation and competing branch admission, and mirror full/bounded
selected reads with nested containers, explicit null/required fields and malformed
values. A correct writer must not be changed to evade the reader's missing path.

### P33/P38 instance: an earlier refusal can mask the negative property

A changed-metric source can return mismatch because an unchanged valid report
already fails to load. The negative is then green before reaching metric replay.
Establish the same selected positive in the actual consumers before mutation and
require the intended refusal reason. A whole compound test remains FAIL even if
an earlier assertion was reached. Exit zero of an observation-only diagnostic
is not a property PASS; keep errors, source versions and unavailable stages typed.


### P38/P40 instance: JSON params are not strict Python-native inputs

A tuple-valued DTO may correctly emit and accept a JSON array while strict
`model_validate` rejects that same array in a JSON-compatible workflow params
plane. Diagnostic: reconstruct the actual workflow state, expose the original
validation cause before any source reader, and record later stages as UNRUN.
Closure move: reuse the DTO's strict JSON validation owner for the complete
mapping, keep its internal tuple and terminal validators, and exercise the real
node before private model assertions. Preserve numeric/boolean/extra/empty/missing
refusals; do not rewrite the fixture as a Python tuple or introduce field casts.
Remove only JSON wire-mode admission and require the same public-node positive
to fail for the intended tuple-domain reason, then restore exact bytes.

Do not promote a saved-artifact read failure into a claim that an earlier node
reached that reader. A source-invalid negative is distinguished only after its
unchanged selected positive passes and the intended refusal reason is observed.
An observation-only diagnostic and a source GO never replace runtime or G proof.


### P38 instance: a value-returning marker is not its input wrapper

A projection helper may accept a result wrapper and return the marked domain
value itself. Applying a second wrapper accessor can fail after a real producer
and source join, before artifact publication. Diagnostic: read the canonical
return annotation and actual return path, then enumerate its current consumers.
Closure move: consume the existing typed return directly, preserving candidate
and source metadata; do not change the owner or add an invented compatibility
wrapper. Prove the real node persists the value and a fresh selected reader
retains subject, source identities and status. Restoring the incorrect accessor
must reproduce the same consumer-body red, not a setup/backend failure.


### P37/P38/P40 instance: fresh construction is not the old receiver

**Diagnostic question.** Can the next actual constructor choose different
settings while the old receiver, class, source and code markers remain unchanged?
`V3-RUNTIME-M1` supplied a concrete variant: changing a Pydantic field default and
calling `model_rebuild` changes a fresh controller while leaving the old typed
instance intact. Recording the old instance or a class token therefore does not
reconcile the configuration that the next real execution will consume.

**Closure move.** Extend the existing pure preparation owner to produce the whole
typed configuration value, select it before comparison, persist it with the scoped
basis, and forward the same selected value through recovery and the actual
materializer/constructor. Compare the complete actual consumer value before
numerical execution and join the producer's consumed value to that same selected
preparation. Unsupported preparation/state remains typed `not_established`; never
omit it, use a representation, substitute defaults or retain old success. Reuse
source/dispatch reconciliation as a separate relation rather than building a
general model-validator attestation subsystem. An ordinary protected POST after
a genuine positive must distinguish default/rebuild and constructor/lookup
changes; removing the actual consumption check while keeping its markers must
fail the intended consumer assertion.

Observation has a separate boundary: reading configuration for a witness is not
executed N5 work. Suspend the existing observer around its own introspection;
assert that actual controller/engine calls remain observed and observation-only
reader/preparation calls do not enter executed-code evidence.

This is the same consumed-constructor quantity and observation-context class,
not a new repair-round count or a G choice. Bounded source review and static
checks do not establish runtime PASS, G acceptance or formal E02 closure.


### P38/P40 instance: mutable destination binding redirects a diagnostic write

**Property.** A preparation/controller write changes only its explicitly designated
run-owned output and leaves every input, dependency, and source-bound artifact
byte-identical at the observed before/after boundaries.

**Proxy and divergence.** A declared output path, successful preflight, or the
current value of generic `path`/`manifest_path` is not proof of the eventual write
destination; a loop can rebind that name to its last input. In
`LOCAL/raw/e02-execution-20261027/node-consumer-check-ready-r1/run_node_consumer_check.py`,
`manifest_path` first names `run_dir/receipt.json`, then is rebound by the
dependency-manifest loop. Static inspection caught the unsafe controller before
execution; no Node dependency overwrite is claimed. The I3 R3 preparation incident
actually overwrote the RAW `pytest_execution_profile.py` with plan bytes. Bad bytes
remain preserved. `repairs/I3-prepare-write-scope-incident-r1/restoration-readback.json`
records the restored input SHA-256 `3e9c1f7f4b6bb313a1ad4cd8fe43dfbf694e62e244eb9e1c360809dca1f32ad7`; this is the profile's content hash, not the JSON receipt hash.

**Distinguishing control and repair.** The synthetic full-main R3 removal control
reproduces the wrong destination and changed input. The corrected R4 full-main
control changes only the intended plan, preserves all six input bytes, and refuses
symlink and hardlink destinations (`cloud/C156/collection-r1/native-plan-r4/fake-preparer-controls-r2/results.json`,
SHA-256 `d699d1d3884e3de4606f19d3a9562d4be07d6db98885c4a5bb5e328aa065cdb0`).
On the actual R4 preparation/run, the wrapper observed all six input path/hash/
device/inode/mtime identities unchanged at the before/after boundaries
(`runner-r1/receipt.json`, SHA-256 `fc14ea970882683682cfe10e928ed4bf5384d4fe9583b778a16f6b691c3ca9c4`).
These checks do not prove no external writer changed-and-restored a byte between
samples; the sole-writer lease remains part of the evidence boundary.

**Closure move.** Give each role a distinct name (`receipt_path`, `plan_output_path`,
`input_path`, `dependency_manifest_path`), validate outputs under one run-owned
root, and compare the complete observed path/input identity sets on success and
refusal. Keep the actual R4 bounded B83 run and independent review source-bound to
R35/06b; they are not a pass on the f3bc source or all I3/B83 criteria.

**Class disposition.** This is one mutable-destination/write-scope class: the Node
controller hazard was caught before execution; the I3 R3 instrument actually wrote
the wrong RAW input; synthetic R3/R4 controls and actual R4 boundary readback now
distinguish the correction. No product/source failure, G acceptance, or closure is
claimed by this register proposal.

### P31/P37/P38/P40 instance: occurrence and quantity provenance

A selected-name projection misses an added overriding input. A known marker
string does not prove the present occurrence was transformed: a configured rule
may match its substrings, and a later raw input may equal a previous marker.
Close the complete source-input class with the actual transform's opaque owned
occurrence, complete call reconciliation and the real prepared send obligation.
Do not weaken a global sanitizer to make bound requests appear idempotent.

Availability is a property of one selected quantity, not values borrowed across
partial nested and top-level containers. Preserve existing product convenience
projections separately from raw evidence. Billable reuse zero is not fresh
provider usage; old counter pairs cannot recover discarded availability.
Testing-only envelope versions do not change a nested product DTO silently.

A self-rehashed call/usage file proves candidate consistency, not its original
exchange or historical bill. Run that joint mutation as the declared boundary
falsifier. Destination admission similarly binds the original complete owned
path before resolution or emission, including dangling/parent symlinks. Use the
actual writer and read its complete write set back; exclusive creation alone
does not establish the owner of a followed pathname.

Cross-owner helpers use documented facades and mandatory governed generated
companions. A root direction-matrix check does not replace the separate hidden
import/public-surface gate. These are bounded software repairs and test drafts;
no G acceptance or formal closure follows from source review.

The same occurrence class reaches actual invocation: entering a byte-bound scope
is not a single-use call. Consume the shared permit before the first await and
exercise sequential/concurrent second calls with one real provider dispatch.
For lifetime, avoid client strong ownership of abandoned prepared/raw inputs;
let caller-held request/coroutine lifetime and weak pending tracking cover error,
cancellation and no-await paths structurally. A nullable quantity container is
unavailable, while an explicitly null declared token is invalid: equal unknown
budget outcomes do not make their load-bearing audit statuses interchangeable.

Presence is part of a quantity's semantics. A nullable normalized DTO cannot tell
absent from present-invalid-null, and serializing its optional counters can
change missing into invalid. Project from actual selected component presence
through one owner adapter; verify quantity/status/total-basis and canonical
presence through both replay wire stages. Never emit an inferred total as a
reported value or let unknown provenance become known in the projection.


### P38/P40 instance: shape uncertainty is not executable provenance

**Diagnostic question.** Does a source analyzer preserve a real negative capability through
lossy projections, or manufacture executable identity from every ambiguous value? The latter
can make ordinary scalar projections refuse while still missing a deferred object passed into
a selected function that ignores its argument.

**Closure move.** Normalize actual payload origins over immutable semantic children, preserve
those origins at type-erasing joins, and enforce unsupported selected-object payloads at the
shared call intake. Keep unresolved operator callability separate from executable payload
identity. Verify scalar and exact-projection positives together with unknown joins, deferred
payload escapes, callback effects and semantic removal/restoration controls. A passing bounded
subset does not clear a source-wide collector or a native compatibility cohort; retain their
actual input denominator and unresolved boundary separately.

### P31/P38/P40 instance: implicit effects and shape-erased carriers

**Diagnostic question.** Does a protected reconstructed body reach an object protocol through
syntax other than an explicit call, or can a real code origin disappear when an output carrier
loses its finite shape? A boolean result and a guarded bit are not evidence that neither happened.

**Closure move.** Apply one default-deny post-body intake to the current expression, statement,
and operator grammar, allow implicit protocols only on proven immutable builtin literals, and
carry protected context through selected helpers. Preserve actual output-member origins when
sequence or mapping shape is erased. Do not attach callee, condition, or known mapping-value
origins to outputs they do not enter. Check refusals together with pure-literal, no-sink, and
non-payload sibling cases. The bounded analysis does not establish arbitrary object lifetime,
finalizer, ambient-concurrency or external protocol equivalence.


**R13 bounded precision disposition.** A selected-source import name and the observed
module-write set do not independently establish the runtime module object's identity,
attribute protocol, and member stability at the protected use. The post-body intake therefore
retains a conservative module-attribute refusal even after explicit call transfer. Its
actual-collector counterexample must be retained alongside a direct-import positive; do not
call this legacy/native compatibility clearance. The smallest missing capability is a
use-site proof of receiver identity and stable attribute dispatch across the selected source
context; the existing abstract module binding and named-write tracker do not provide it.

**Dictionary order and branch effects.** A collector that visits a value before its key can emit a
stale import target. Reversing that order alone exposes a separate shared-namespace leak: a helper's
conditional global write can escape the branch that the scanner is evaluating. The controlled
counterexample changes a previously correct target into an incorrect one while the matching
registry remains green. Close the class with Python-order traversal and branch-local namespace
effects joined over actual control flow, or refuse unproven effects without rejecting legitimate
source. A broad syntactic key-call refusal would also reject ordinary existing dictionary displays.
Custom-key hashing and deferred generator consumption have separate controlled wrong-target
examples on the pre-change collector; neither example establishes the full-source gate status.

### P38 instance: provider JSON schema diverges from native design validation (2026-12-04)

**Diagnostic question.** Does the emitted provider schema admit a missing or empty native-required
collection, or expose a value that canonical materialization derives and the model must not set?

**Divergent cases.** The provider projection left four nonempty arrays optional, then exposed
`outcome_of_interest.query_coordinate_status` in both object variants although the native path
derives it from coordinates and rejects it when coordinates are absent.

**Closure.** Mark each of the four arrays as required and set its minimum length to one. Omit the
derived status from both provider variants. Verify that the provider schema and native validation
reject each absent or empty array and a supplied status without coordinates. Native validation
continues to reject blank array members where required.

### P10/P15/P38 · A well-formed reply can belong to another stage

**Diagnostic question.** Would a formalizer payload pass as a clean review or a revision?
Does a label naming a population change the participants reached by the actual selector?
When replaying a parent, child or revision, which problem frame and exact bundle did the
critic see? Can an earlier failure or a grammar fallback hide a stale review?

**Repair.** Require an explicit finding list and a stage-specific revision. Preserve omitted
fields and distinguish an explicit removal from a parse failure. Charge every attempted call.
Compare declared terms with the resulting action and retain the exact refusal in history.
Keep unresolved populations pending. Test the actual included and excluded people before
claiming a mapping. Project only known diagnostic coordinates to terminal consumers.
Keep historical replies immutable. Bind a new synthetic review to the actual frame and
bundle in the request and retain its candidate status. Test an unavailable critic and a
well-formed review of a different bundle separately. Verify that the positive case reaches
the intended consumer with the selected observation and without an extra fetch.

### P35/P38 · Distinct records can describe the same action

**Diagnostic question.** Can replacing a missing option with a renamed copy keep both the
producer's diversity gate and its independent coverage check green?

**Repair.** Preserve the attempt denominator separately from distinct action semantics and
grounded candidates. Compare the normalized actions bound to the source rows, including the
selector, parameters and active interval. Change just the IDs, then change an actual term.
Missing source content cannot establish diversity. Historical recording identities remain
useful for replay and cannot substitute for the action comparison.

### P04/P29/P38 · A search template can masquerade as its evaluated variant

**Diagnostic question.** If a search adds a family, varies a parameter or filters an alias,
can a caller's original ID or digest still label the evaluation, journal or selection?

**Repair.** Bind the finished template, then derive each evaluation context from the actual
proposal. Keep template identity separate. Check each alias before folding equal programs
and bases. Exercise opposite eligibility decisions in both orders at a one-slot limit,
mutate a nested input after search, and require both journal and ranking to refuse it.
A consistent candidate identity alone confers no right to reuse or release an evaluation.

### P04/P33/P38 · A failed test stimulus can impersonate loss of authority

**Diagnostic question.** Did the intended source change actually occur between the two
consumer reads, or did the setup itself fail before entering the operation?

**Repair.** Establish successful selection first. Change one fact through the governing
owner and read back both that fact and the unchanged original. A completed job cannot
return to the running state to simulate revocation. A second completion can test loss
of uniqueness. It cannot establish withdrawal by the issuing institution. Check the
specific reason at each consumer and verify that the operation under test ran.

### P02/P05/P33 · A reader refuses after a planner has already written

**Diagnostic question.** Can an acquisition controller persist a report in a foreign
store or call an unsupported writer before the route reader checks its evidence?
A direct replay can miss both failures. A temporary source repository in a test
can also mask the absence of a job-owned store.

**Repair.** Establish the selected writer and its profile readback capability
before persisting the first report. Check the job owner's store identity at that
point. Run the controller with valid, missing, unsupported and foreign stores.
Check the exact cause, absence of foreign writes, absence of a receipt and absence
of a second simulation on refusals. For the valid case reopen both job contexts,
check the numerical result separately and retain the original grounding limits.

### P06/P07/P12 · Saving a request changes the selected input

**Diagnostic question.** Can each accepted input be serialized, reopened, and used by
a second planner with the same source, profile, version, options and meaning?
A serializer can invent a forbidden selection by emitting an absent field as null,
or inject workflow defaults that a direct method never accepted.

**Repair.** Preserve presence at the owning boundary. Keep the input validator strict
and use its consumed field set when projecting mutually exclusive inputs. Preserve
user-supplied map values. Test Python and JSON replay, rejection of explicitly invalid
values, field projection and a second real consumer. Check the published schema and
generated client separately. Establish origin before interpreting older ambiguous rows.

**Reference subclasses.** Does the first execution reach the same decision as a fresh
reader when a producer supplies a specialized artifact reference? A nested reference can
reopen as its declared base type. Comparing Python classes can then change the result
even though every persisted field agrees. Compare the full validated selection in its
canonical wire representation. Preserve the manifest profile, roles, times, values and
limitations. Exercise a specialized reference on the producer path, reopen it in the
consumer and change one material field to check that the mismatch is still rejected.

**Historical reader identity (P07/P32/P38).** Does the compatibility test
actually retain the earlier writer's input, reader contract and manifest? A
new writer with an old version label cannot detect a change in the bound
reader schema. Reopen a retained record with its exact historical contract,
recheck current access and compare the decision, including refusals. Alter
each binding independently and prove that a historical read grants no right
to dispatch, settle or promote a new result.

**JSON model selection.** Does the actual reader reopen a writer's nested tuple,
decimal and optional fields in both historical and current versions? Decoding
to a Python mapping first can lose the distinction between wire and native
types. An ambiguous union can leave nested values unadapted. Select the
concrete reader from the admitted artifact kind and version, keep the Core
profile, alias and manifest checks, and use strict JSON validation at a plain
JSON boundary. Test a real persisted round trip, the other version and a wrong
type or incompatible profile. A constructor-only test misses this failure.

### P04/P10/P15 · A lost objection changes the decision

**Diagnostic question.** Can matching a familiar word, accepting a contradictory
verdict, or dropping an unreadable entry make the same design pass on replay?
Can a model's unsupported objection by itself establish an institutional refusal?

**Repair.** Keep the submitted verdict and the complete issue list. Recheck the
actual subject and deterministic prerequisites independently. An unresolved
objection can request review without establishing a prohibition. Resolve it against
the cited field, version and applicable rule before changing its standing. Exercise
a clean approval, a real blocker, an unsupported objection, a missing prerequisite,
and a damaged or foreign result through the selected worker and downstream decision.

### P02/P05/P12 · A supervisor decision is ignored by its caller

**Diagnostic question.** Can a skipped or failed group trigger an unrecorded direct
attempt? Does the next stage actually consume the elected output, including when
the first response loses or another worker fails?

**Repair.** Keep intentional direct execution separate from supervised execution.
Make the consumer use the recorded representative of a successful winning task.
On refusal or missing output preserve the reason and end the attempt. Any new
attempt needs its own admission. Count calls at the executor, compare them with
the trace, and test no admission, exhausted attempts and a mixed group. A group
limit alone does not establish a shared remaining budget.

### P07/P08/P35 · The holdout name conceals overlapping units or future rows

**Diagnostic question.** Does a repeated row pattern still isolate the intended
units and periods when a panel has a different number of periods? Can a new
optional field change an older world's identity or change an old split silently?

**Repair.** Bind the time cutoffs and reserved units in the versioned design.
Verify membership and disjointness on the actual training, calibration and test
rows. Check the earlier artifact without the new field. Compare the forecast
across paired futures before comparing observed outcomes. Expose the numerator,
denominator and failed group limit even if the overall metric passes. Retain
negative results and fix the next independent design before inspecting its outcomes.

### P02/P35 · A shared limit is applied once per child

**Diagnostic question.** Can two channels spend the same operator minute or two
repeats each consume the full budget for one arm?

**Repair.** Identify the resource, its owner and its time window. Aggregate all
claims on that resource before the decision. Check one combined overrun with
individually feasible claims, independent resources, a missing claim and a
permutation. An unknown cost cannot erase an established lower-bound breach.

If service assignments overlap, are people or deliveries being counted? Unless
a common delivery is established, bound the possible work by both the distinct
people and the listed assignments. Test capacity below, inside and above the
interval. A crossing interval cannot establish that the resource suffices.

### P27/P35 · Counting the denominator consumes the inspection budget

**Diagnostic.** Does opening one candidate enumerate every subset size first?
Can an exact count and its neighbor survive the report, page and cursor readers?

**Repair.** Share size-bounded counting and direct rank lookup. Compare order
against exhaustive small inputs and inspect a late selection from a wide space.
Keep arithmetic exact and verify the stored representation across the safe JSON
number boundary without changing process-wide integer parsing. Count feasible
or measured candidates separately from the size of the space.

### P03/P35/P40 — Empty projections can conceal later eligible records

**Diagnostic.** Does a reader advance by raw positions or by the number of
visible projections? Can a late unique match be distinguished from a second
match in another design under the same owner? A correct filtered count on
one page cannot establish either exhaustion or uniqueness.

**Repair.** Bind the cursor to its recipient, query and ordered source
generation. Recheck eligibility on every read. Keep the raw span, visible
count and full denominator distinct. Verify an empty visible first page with
a later exception, then a source-only change and a changed recipient. For
one exact lookup use the owner's complete scoped index and count matches
before projecting them. A page of candidates cannot establish uniqueness.

### P10/P29/P40 — A stable array position can acquire a different owner

**Diagnostic.** Which identity owns each carried value and each incident
relationship after reorder, departure or replacement in the same step?
Matching dimensions and equal live counts can conceal a transfer.

**Repair.** Bind the seed to the selected data and row order. Carry a value
or edge only across a proven identity match. Exercise departure and immediate
reuse of the same slot, inspect the surviving neighbors, and propagate a
shock through the resulting graph to detect a stale edge.

### P02/P10/P37 — A selected source can leave the model inputs unchanged

**Diagnostic.** Which observed field produced each numerical input? If one
measurement changes while the model and scope stay fixed, can the reader
reproduce the change or explain why the measurement cannot affect the result?
A manifest edge establishes source selection. It can coexist with a model whose
inputs come entirely from supplied assumptions.

**Repair.** Trace the field, group, units, time window and transformation into
the calculation. Reopen the same case after a single source change, then remove
the binding. Verify both the input and the downstream choice. Where derivation
is unestablished, preserve the conditional comparison with that limitation on
every current surface. Reconcile historical numbers before applying current
limitations. Check the consumer with only that limitation removed.

### P05/P29/P38 — Restoring a selected view can create a default claim

**Diagnostic.** Transfer only an authorized manifest profile. Publish it
as a run output and reopen it after recovery. Did either operation claim
a default view? Can a different cell read the same bytes under a different
purpose? Does a request for the selected view require a default that was
never transferred?

**Repair.** Preserve the selector through publication, recovery and delivery.
Reconcile the selected manifest with the current scoped ownership record.
Distinguish a legitimately absent default from a missing claimed manifest.
Exercise both cases, substitution of the selected view and a protected sibling
under the same content ID. Verify the response and the ownership records.

### P10/P37/P38 — Defaults can supply the missing evidence

**Diagnostic.** Remove the declared outcome range, replace distinct controls
with copies, or make both rankings constant. Can a default interval, a stored
success flag or a numeric fallback still authorize the same conclusion?

**Repair.** Resolve the population, support and distinct required checks at
the producer. Carry the reason for an unavailable result through storage and
both claim projections. Compare a missing premise with an explicit one and
with a changed one. Read the persisted decision and verify that an undefined
comparison cannot promote a candidate, even when a neighboring control passes.

### P10/P37/P38/P40 — A selected proof can disappear behind a summary

**Diagnostic.** Keep a favorable earlier summary and remove one selected
child at a time. Can any sibling evaluation still infer a unique equilibrium,
a stable response or a transferable payoff from a missing observation?
Can the same causal abstraction support two games with opposite best actions?

**Repair.** Resolve the selected evidence before deriving a verdict. Preserve
the difference between an optional unselected input and a selected input
that could not be verified. Check each consuming evaluation independently,
including the unconditional ones. Keep macro-game diagnostics scoped through
persistence, projection and historical readback. Require separate evidence
before transferring to another game. Pair each removal with a supported
control and verify the operative values as well as the displayed status.

**Adjacent checks.** Keep the response fixed and vary which population,
intervention, observed group and joint outcome the reader asked about.
Does a selected trial become an observation, a shifted source become a
target, or a marginal answer silently stand for two potential outcomes?
Require the same law through dispatch, compilation, formula and summary.
Compare two mechanisms with every supplied law in common and different
answers to the requested question. A correct refusal can pass its test
while the capability and the release claim remain unestablished. Replay
the opposite signal direction as well, including a warning badge next to
explicit negative fields on a reading surface.

### P10/P12/P37 · Measurements can change meaning on the way to a decision

**Diagnostic.** Keep the number and the job identifier fixed. Replace a
measured charge with elapsed time, a period deficit with a balance, or a
settled payment with a reservation. Can the reader still establish the same
claim? Can an identical record from a different attempt satisfy the check?

**Repair.** Follow the value back to the producing operation. Reconcile the
selected source, attempt, unit and time interval at the consumer. Keep
an observed duration usable when monetary evidence is missing. Withhold
a complete total when any required component is unknown and distinguish
a verified zero from absent data. Replay without the local copy and then
remove the source itself. Use a generic cost metric for synthetic ranking
tests and a verified period flow for a fiscal assertion.

### P02/P07/P38 · A completed producer can have conditional outputs

**Diagnostic.** Does restarting an ordinary workflow require a regional
input that the original operation never selected? Could a missing selected
input pass the same check just because the producer already ran?

**Repair.** Declare presence and nullability at the consuming node. Check
the same branch selection on the original run and at resume. Exercise a
valid unselected branch, a selected branch with all inputs and the same
branch after removal of a required artifact. Resume after two real saves
and verify the final result and the number of producer effects. Compare
the live adapter and the checkpoint against the same input rules. A read
can be optional and still change the result on replay. Retain the
difference between absence, null and a selector of the wrong type.

### P07/P10/P33 · A declared tensor can differ from the value consumed

**Diagnostic.** Could two close source values round to the same stored
value even though the port requires exact representation? Can a declaration
on a different model or a different population explain those same numbers?

**Repair.** Reopen the selected declaration and obligation set for the
compiled model. Join rows by the selected entity keys and reproduce the
physical encoding under its declared error bound. Compare the type, shape
and bytes with the stored state and actual call. Test rounding across the
declared bound, a changed key and a mismatched declaration. Preserve limits
on units and population coverage when those facts remain unverified.

### P05/P29/P37 · A current binding and an observed event answer different questions

**Diagnostic.** Could an ordinary process see the exact current source, code and
objects while lacking a record of their creation? Conversely, could a retained
event survive replacement of a bound value? Test both cases at the consumer.

**Repair.** Retain the current provider, importer and selected object in a
source-only read. Reopen the source and compare mutable members when the read
is used. Bind the evidence basis into the identity. An appointed execution must
also reconcile its actual initializer event. Remove that event with all values
unchanged and require refusal. In a plain process verify a clean current read
and refusal of protected use. Change one importer, one nested value or the
provider module, then check the same reader again.

**Import-order control.** Compare direct and nested entry points with a real
lazy export populated in only one process. Ordinary source identity binds the
source-selected routes, including intermediate modules. It must stay the
same across that pair. Revalidate every loaded export separately and reject
replacement or removal of a pinned object. An N6 build receipt deliberately
binds the full measured manifest and binding snapshot. Equal ordinary identity
does not make receipts interchangeable across different measured snapshots.
An N5 execution continues to bind its own retained history.

**Representation control.** Can both readers interpret one admitted field with
the same discriminator and provider identity? Do they compare origin paths in
the namespace of the recorder? Produce a single passive metadata representation
after checking the appropriate import evidence. Try the real export, an
unchanged relative suffix under a foreign root, and a changed discriminator.
For audit and full-check siblings, change quarantined evidence alone and then a
governing input. Use one projection for the decision and retain the full
observations and integrity checks in both readers.
