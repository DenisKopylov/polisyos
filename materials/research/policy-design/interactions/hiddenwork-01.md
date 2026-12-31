# Count case preparation before the benchmark clock

## Decision

Use a three-part cost statement for PolicyOS benchmark cases. Start the task clock when a content-bound input packet and its read authority are frozen. Keep a preparation clock from raw case assignment to that freeze. Report total human time, elapsed time, and system spend across both. Break cost into suite/version work, case-specific work, and per-run revalidation plus execution. Allocate shared work by the actual assigned case-runs that used it, and show the observed break-even point for reuse. Keep setup failures in the denominator.

This measures the economics of producing usable inputs. [autonomy-08.md](autonomy-08.md) evaluates human contribution across execution arms. [returnloop-01.md](returnloop-01.md) examines first-member intake from a cold source. This case holds the benchmark's execution method constant and compares preparation cost.

## Confirmed path and gap

`ScientistAgentFabricRequest` in `policy-engine/src/polisyos/scientist/agent/fabric.py` is documented as receiving already-resolved retrieval context. Its `problem_frame` and `data_context` fields are ready before orchestration. `AccessScope.from_user_claims` in `policy-engine/src/polisyos/core/security/access_scope.py` carries tenant, cell, principal, roles, PII tier, MFA, and identity references. The step-up path in `policy-engine/src/polisyos/runtime/http/step_up.py` binds a human principal and exact route, permission, resource, body digest, and assurance class for protected actions.

These are real request and authority controls. In the inspected Fabric request shape, no field ties pre-clock labor to a versioned input manifest or reports its shared and per-case cost. That is a bounded observation about this call contract. For an accepted result, use the decision-grade export consumer described in autonomy-08, where the current Claim Ledger head is rechecked. A loop's convergence status alone does not close this measure.

## Evidence and counterexample

METR defines task length using typical expert-human completion time, then separately describes model access setup, development-set scaffold elicitation, six test runs per task, restarts, and a typical one-to-two weeks of calendar time for its evaluation process. The task-length metric and the benchmark's preparation burden answer separate questions ([paper](https://arxiv.org/abs/2503.14499), [evaluation procedure](https://metr.org/time-horizons/)).

OSWorld's original benchmark gives each task an initial-state configuration and custom execution evaluator ([paper](https://arxiv.org/abs/2404.07972)). Its current setup guide separates a Cloud administrator from a disposable test user, checks that browser and API access resolve to the same user, and preserves an explicit 361-of-369 task option when eight Drive tasks cannot be configured without weakening the test environment. It also calls for separate accounts across concurrent evaluation environments. This is a useful example of legitimate authenticated input and declared coverage; the task's account preparation is observable work ([setup guide](https://github.com/xlang-ai/OSWorld/blob/main/SETUP_GUIDELINE.md)).

BrowserGym standardizes one task and agent interface across six benchmarks and reports a multi-benchmark experiment using that shared code base ([paper](https://arxiv.org/abs/2412.05467)). This is a concrete counterexample to charging every shared setup anew. The authors do not report person-hours saved, so PolicyOS should measure that saving rather than assume it.

## Proposed comparison

Use a held-out synthetic heat-relief case with a 100 accessible evening seat-hour threshold. One district record is stale and one source endpoint is unavailable. Compare a per-case manual packet path with a reusable typed source adapter, problem-frame template, and sandbox-identity setup. Use the same evaluator, agent, tool limits, and final packet bytes in both. The benchmark input manifest freezes the raw request, source refs and content hashes, relevant time roles, problem frame, rule/schema version, audience, mandate, tenant and cell, principal, permission, issuer/audience, credential reference, verification state, and expiry. Keep credential secrets outside the packet and prompt.

Give both paths the same valid, task-limited authenticated test principal and mandate as a control. This preserves the real permission boundary while isolating preparation work. Reuse identity setup only while principal, tenant, cell, audience, action scope, and expiry remain valid. Charge actual refresh, correction, and re-authorization work to the affected case or run. Compare human minutes, elapsed time, machine/provider spend, input defects, and consumer-verified admissible outcomes over the full assigned denominator. Report the actual suite-version cost and the number of runs used to amortize it.

Before freeze, show packet assembly and any missing source or scope state. Enable **Start task clock** only after freeze. After freeze, show the frozen version and both task and preparation totals. A stale source or expired scope moves the case to revalidation and creates a new input version. Keyboard-readable text states are sufficient.

The stale district keeps the outcome limited, and the unavailable endpoint stays unresolved. The valid-scope control should preserve the same admissibility result across preparation paths. An expired credential or foreign cell should block the dependent read. Adding an irrelevant preparation note should leave the result unchanged. An agent cannot turn the supplied mandate into a human signature or publication authority.

## Pattern pass and falsifier

P05, P08, P13, P26, P29, P35, P37, and P38 apply. The risk is promoting post-freeze task duration into a total-cost claim, or diluting authority while standardizing access. The target pattern is a frozen input manifest plus a cost ledger joined to a fresh decision-grade consumer. For this proposed measurement, the preparation ledger is `artifact_missing`, its binding to accepted outcomes is `bridge_missing`, the split cost view is `surface_missing`, and exact-input plus invalid-scope replay is `semantic_test_missing`.

Falsify a savings claim if the reusable path does not lower total measured labor or spend at any observed scale while preserving packet identity, scope, denominator, and consumer outcome. Falsify the gap if an existing record already binds these costs and inputs through that consumer, including failed setup, stale-source and scope-refusal cases.
