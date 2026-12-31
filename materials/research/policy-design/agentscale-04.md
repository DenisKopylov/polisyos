# Context compaction must preserve open work, provenance, conflict, and time (candidate research)

## Question

How can an agent keep a small working context without dropping an unresolved duty, misusing an old fact as current, or flattening a disputed claim into apparent agreement?

Separate a **durable case record**, a **typed view of obligations and assertions**, and a **temporary prompt-sized context**. A summary can guide the next step. It should not become the sole record that justifies an action.

## What existing systems show

Temporal records workflow events so a worker can reconstruct progress after a crash. Activities are separately retried, and Temporal recommends idempotency to avoid repeated external effects. This is a strong recovery pattern. Its execution history does not itself establish whether a source is true, a law applies to a place and date, or a public claim remains justified. [Temporal Event History](https://docs.temporal.io/encyclopedia/event-history), [Temporal Activities](https://docs.temporal.io/activities).

LangGraph separates a thread checkpointer from cross-thread application storage. Its replay starts from a checkpoint and re-executes later model calls, API requests, and interrupts. Its docs also disclose crash windows for recent and initial checkpoints. This helps resume work, but an application must still define facts that cannot be omitted and rules for reopening affected conclusions. Replaying a model call does not reproduce the same model decision. [LangGraph persistence](https://docs.langchain.com/oss/python/langgraph/persistence), [checkpoint replay and durability](https://docs.langchain.com/oss/javascript/langgraph/checkpointers).

MemGPT lets the model decide what to move between main context and external memory, search and edit stored memory, and change its context to reflect its objectives. That supports flexible work across windows. It also means memory edits need separate provenance and closure controls before they can carry policy obligations. [MemGPT, sections 2.3–2.4](https://arxiv.org/abs/2310.08560).

MemoryBank stores dated conversations, daily and global summaries, and user portraits. It uses elapsed time and significance to adjust retention. Its evidence concerns recall and companion dialogue. A memory decay score cannot establish that evidence expired, an authorization ended, or a statutory review duty is complete. [MemoryBank, sections 2 and 4](https://arxiv.org/abs/2305.10250). Letta documents an inspectable Git-backed memory filesystem and optional background “dreaming” that reorganizes memories when context is compacted, with optional agent review. Version history aids auditing. The docs do not establish typed claim provenance, conflict handling, or mandatory retention of every active obligation. [Letta Memory & dreaming](https://github.com/letta-ai/letta-docs-md/blob/main/configuration/memory/index.md).

Zep’s Graphiti design keeps a history of facts and relationships with validity periods. This is a useful reference for evolving assertions. Its reported benchmark results come from the system’s authors, so they are leads for comparison rather than independent evidence of performance on policy decisions. [Zep, sections 1 and 5](https://arxiv.org/abs/2501.13956).

## What evaluations miss

Long-context capacity does not ensure reliable use. Liu et al. found that models often use relevant facts less reliably when the same material is placed mid-context. RULER extends simple “needle” retrieval with multiple needles, aggregation, and multi-hop tasks because a single fact lookup misses important context failures. [Lost in the Middle, sections 2–4](https://arxiv.org/abs/2307.03172), [RULER](https://arxiv.org/abs/2404.06654).

LongMemEval tests updating, temporal reasoning, multi-session synthesis, extraction, and abstention. It reports a substantial gap between systems given only required evidence and systems given the longer history. LoCoMo examines long conversations with temporal and causal relations, but generated dialogue is still only a proxy for institutional work. [LongMemEval, sections 3–4](https://arxiv.org/abs/2410.10813), [LoCoMo, sections 3 and 7](https://arxiv.org/abs/2402.17753).

A July 2026 preprint, MERIT, scores persistent memory by tool use, resulting world state, and full token cost. It reports stale-value actions even when the current value is also in context, and results that vary when retrieved content order changes. This is one preprint and synthetic benchmark. Its useful design lesson is to score the action and state, not recall alone. [MERIT, sections 3 and 5](https://arxiv.org/abs/2609.05441).

## Recommended boundary for PolicyOS

Use three separate records:

1. **Source-bound assertion.** Store claim and scope, source and producer, authority purpose, observed time, validity interval, content identity, review trigger, and links to assertions it supersedes or contradicts. Facts with different dates, populations, or jurisdictions are not automatically contradictions.
2. **Open obligation.** Store the protected decision, unresolved condition, dependencies, accountable actor, deadline or event trigger, and acceptable closure evidence. Close only on that evidence or an authorized recorded decision. Expiration should reopen or invalidate dependent claims. It must not silently erase the duty.
3. **Context projection.** Give the next worker a concise summary, all active obligations, source links, and visible disagreements. Keep underlying records addressable and bind the projection to an input version. Rebuilding the projection must not depend on the previous summary alone.

This fits PolicyOS’s typed-evidence and custody boundary. The existing [agency-06 research](agency-06.md) describes a real advisory-memory path that checks source, scope, applicability, and expiry before use. It also identifies a missing rule-version invalidation bridge. The design question here extends that finding to open obligations and disputes across context compaction. It does not establish a missing live path, or justify a parallel memory authority.

Reuse durable workflow progress, the existing claim ledger, CAS artifacts, and invalidation paths. Add the typed projection only where a real consumer needs it. Retrieval may suggest relevant evidence. It cannot erase obligations or decide contested facts. PolicyOS can assess how external acts affect its own claims, while the issuing institution retains authority for those acts.

## Minimal distinguishing experiment

Create one case where rule A applies through June 30. A signed replacement, received July 3, says rule B has applied since July 1. Keep an obligation to recheck authority before publication, then surround the case with many irrelevant notes and compact repeatedly.

A June 20 question should resolve to A. A July 5 question should surface B with its source, receipt time, validity interval, and open recheck obligation. Neither may pass publication while that obligation remains. Change only the replacement source to an unverified draft and it must remain a candidate. Remove only its source reference while preserving the summary and the dependent conclusion must reopen.

Measure obligation retention, as-of correctness, visible conflict, response to source removal, stable recovery, and full retrieval cost. Test exact small cases first, then vary distractor count and position. Recall scores alone are insufficient.

## Practical consequence and disconfirming observation

Compacted context should be a replaceable view. PolicyOS already has source checks and expiry for one advisory-memory path. The unresolved question is whether active obligations and contradictions survive every compaction and consumer as load-bearing typed state. This finding is disproved if an ordinary policy run passes the as-of, draft-source, and source-removal pairs after compaction, then a freshly read consumer preserves the obligation and blocks publication correctly.
