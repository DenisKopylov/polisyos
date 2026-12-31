# Shared-resource admissions across independent cases

## Finding

Two locally feasible plans cannot both be described as jointly feasible when they rely on one external resource pool. A common case identity, matching hashes, or independent compare-and-swap on each case says nothing about whether the resource owner has committed the same residual capacity to both.

Apache Airflow 2.10.5 is a concrete implementation reference for the narrower concurrency problem. A pool exposes a slot budget; tasks claim one or several slots. Its scheduler selects work against pool limits, atomically changes task states, then dispatches. For high availability, Airflow explicitly serializes that critical section by locking pool rows with `SELECT … FOR UPDATE`; a competing scheduler skips the section on supported databases or waits. [Pool capacity implementation](https://github.com/apache/airflow/blob/2.10.5/airflow/models/pool.py#L153-L185) · [Scheduler admission and lock](https://github.com/apache/airflow/blob/2.10.5/airflow/jobs/scheduler_job_runner.py#L333-L360). The tagged scheduler test exercises pool-constrained task selection, [`test_find_executable_task_instances_pool`](https://github.com/apache/airflow/blob/2.10.5/tests/jobs/test_scheduler_job.py#L731-L762). It is evidence for the pool calculation; this test does not itself reproduce a two-transaction race. [Airflow’s HA explanation](https://airflow.apache.org/docs/apache-airflow/2.10.5/scheduler.html) notes that shared database locking keeps the operational design simpler than adding a separate consensus service.

This does not establish external authority over a real bus, clinician, budget, or service capacity. Airflow’s database is the owner of the scheduler’s own pool records. A policy system can consume a provider’s signed current pool observation as evidence. A real reservation requires a provider-owned atomic reservation operation or an already coordinated complete allocation receipt. A stale read is not an allocation.

## Reuse boundary in PolicyOS

PolicyOS already models shared capacity inside one joint candidate calculation. [`multi_region_program.py`](../../../policy-engine/src/polisyos/runtime/quality/multi_region_program.py) binds a shared operator pool and composes its interval across local regions. Its tests preserve `contested` when an interval overlaps the resource limit. [`policy_trajectory.py`](../../../policy-engine/src/polisyos/runtime/quality/policy_trajectory.py) allocates one declared pool over channels and refuses an equal-priority tie instead of inventing which channel receives the last unit. `PolicyDeliveryCapacity` explicitly describes a local scenario.

A lower-cost next step is to reuse these composition and refusal rules for a declared multi-case portfolio, then wire the joined result to current signed issuer evidence. Do not create a second reservation ledger. The package-holder reader currently scopes its signed capacity purpose to one exact package hash, which protects package exchange but cannot establish an issuer-wide residual shared across independently selected packages. [Exact-package capacity scope](../../../policy-engine/src/polisyos/runtime/quality/policy_package_exchange.py#L70-L114). Keep resource assignment and physical dispatch with the issuer. PolicyOS can explain the dependency, expose conditional feasibility, and invalidate affected claims when the issuer’s basis changes. This fits P02/P05/P12/P37/P38.

## Deciding test

Use one issuer, canonical pool, unit, and overlapping time interval. Two independent cases each request six units from a current, issuer-authenticated capacity of ten. Both local calculations may pass. The joined result must refuse to call both plans jointly deliverable, and an absent or changed issuer receipt must leave the bound unresolved. Keep the signed capacity and the assignment record distinct.

Negative controls should show that both plans remain feasible for different issuer pool IDs or non-overlapping periods. For an actual reservation API, race two transactions behind a barrier with idempotency keys and verify that at most one six-unit reservation is durable. Let a delayed response from an older epoch arrive after the issuer reassigns capacity; preserve it in history but do not make it current. Different pools and periods should pass this control without a global lock.

This is a bounded proposal for a new cross-case bridge. Existing one-program aggregation does not by itself prove live capacity ownership across independent cases.
