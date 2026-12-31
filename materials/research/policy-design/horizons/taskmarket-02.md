# A Posted Cap Should Gate Optional Task Offers

## Decision

Should PolicyOS assign one optional task to a prequalified candidate under a posted resource and time cap, solicit quotes, or schedule from measured demand? Use a posted cap with explicit accept or decline, reserve before dispatch, and settle observed resource use afterward. Quotes or auctions fit only when candidates have strategic agency, private cost matters, and an institution owns procurement. Internal workers without strategic agency should be scheduled from calibrated demand profiles against a shared capacity ledger. Acceptance records availability. It cannot establish verified quality.

Price is a contractual money term. Resource opportunity cost is staff or compute capacity displaced. A shadow price is an authorized marginal ranking weight. Keep these separate. The hard cap controls admission. A shadow price can rank feasible options inside it. PolicyOS records resource evidence and does not become a payment or administration system.

## Prior work and current path

`selection-01.md` covers logged assignment support and counterfactual quality. `followup.md` measures ledger storage growth. `interactions/versions-02.md` studies allowance auctions. `interactions/voice-05.md` covers tender correction. This case isolates task acceptance and private cost.

Confirmed in the checkout, `GatewayRouteBudget.admit` in `policy-engine/src/polisyos/scientist/orchestration/llm/dispatch_budget.py` reserves its tariff maximum through `FileBudgetLedger.reserve_compute_once` before the gateway request. `GatewayRouteBudget.settle` can verify a signed receipt and store actual charge. A separate live response path runs through `TracedLLMClient._settle_provider_response` and `BudgetMiddleware.settle_producer_event_safe`, recording reported, estimated, or unknown cost. `context_windows.py::_window_charges` and `provider_quality.py::evaluate_provider_quality_probe` consume settled records. The signed-receipt path is `producer_missing` in this scope because `GatewayRouteBudget.settle` has no in-source caller. No task offer or private task-cost producer appears here. The USD tariff records model-provider billing.

## Compared mechanisms

Bajari and Tadelis model private cost and procurement contracts. Their construction account finds little evidence of private information at contract start, while their model prefers cost-plus terms as projects become more complex and adaptation costs grow. This does not establish a quote auction as best for worker or agent tasks. [Bajari and Tadelis, “Incentives versus Transaction Costs,” §§1–4](https://www.edegan.com/pdfs/Bajari%20Tadelis%20%282001%29%20-%20Incentives%20versus%20Transaction%20Costs%20A%20Theory%20of%20Procurement%20Contracts.pdf#page=2). Akerlof’s original adverse-selection model explains how informed sellers can withdraw when buyers use pooled quality signals. Its goods-market scope limits direct transfer to tasks. [Akerlof, “The Market for Lemons,” §§I–II](https://pims.math.ca/files/Akerlof1970.pdf#page=2).

Airflow’s pool mechanism assigns task weights through `pool_slots`. The scheduler updates pool capacity during task selection. A version 3.4.1 test fixes a six-slot pool and five tasks requiring two slots each, then verifies that three can queue. This handles declared capacity weights. It does not estimate hidden costs or quality. [Airflow 3.4.1 pool documentation](https://airflow.apache.org/docs/apache-airflow/stable/administration-and-deployment/pools.html), [scheduler function](https://raw.githubusercontent.com/apache/airflow/3.4.1/airflow-core/src/airflow/jobs/scheduler_job_runner.py), [matching test](https://raw.githubusercontent.com/apache/airflow/3.4.1/airflow-core/tests/unit/jobs/test_scheduler_job.py).

Bind an offer to the versioned task, eligible candidate set and competence evidence, resource owner and time window, cap units, deadline, and cap rule version. Record offer, accept, decline, timeout, reservation, dispatch, settlement, and verifier outcome separately. A stale cap requires fresh admission. The consumer should count verified work and measured resource use separately. A candidate quote remains a candidate-reported cost until independently reconciled.

## Adverse-selection counterexample and discriminator

Use one simulated task, one attempt per replay, the same task split, replication count, verifier, competence pair, and fixed H-first offer order. Resource units below are not money. Candidate H has hidden use of 9 units and quality 95/100. Candidate L uses 4 units and has quality 70/100.

| Posted cap | Event sequence | Verified result |
| --- | --- | --- |
| 8 units | H declines, L accepts, reserve 8, dispatch, settle 4 | L scores 70/100. H has no verifier label. |
| 10 units | H accepts first, reserve 10, dispatch, settle 9 | H scores 95/100 in one hidden world, or 20/100 in another. |

The two hidden worlds have identical records at cap 8. The observed increase of 25 points reflects who accepts and performs. It cannot identify a cap effect on candidate quality. Treating H’s decline as a verifier failure would manufacture a zero. A timeout after dispatch leaves resource use unresolved and retains the hold. Missing settlement cannot count as free work. A cap breach needs visible settlement evidence and a physical enforcement limit because post-dispatch accounting cannot undo an effect.

Use a sealed synthetic replay only. Hold the task split, replication, competence pairing, owner window, and verifier fixed while varying posted-cap, quote, and deterministic-scheduler rules across matched cases. Compare verified completion per offer, actual resource use, timeouts, and quality among completed tasks. Keep declines and timeouts outside the verifier denominator. Permute candidate IDs as a negative control. Assignment and spend should remain unchanged. Quotes would weaken the recommendation if independently reconciled quotes predict actual use and reduce total use at the same verified-completion rate. If internal profiles predict capacity and workers have no strategic response, deterministic scheduling should win on lower selection burden. No experiment was run.

## Pattern pass

P02 covers the task bridge. P05 keeps resource evidence outside institutional authority. P10 requires a semantic acceptance and decline control. P21 grounds capacity. P24 makes strategic response explicit. P35 aggregates claims by owner and time window. P37 distinguishes reconciled use from candidate assertion. Task-private cost remains `producer_missing` and `consumer_missing`. Provider receipts do not complete it. Payment and administration remain `surface_out_of_scope`.
