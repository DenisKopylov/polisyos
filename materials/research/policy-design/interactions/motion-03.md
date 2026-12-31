# Trustworthy progress for long policy runs

## Decision

Extend the existing control-job read path into a phase-first progress surface. Show a percentage only when the producer supplies a stable numerator, denominator and scope revision for the current phase. Keep execution state, read freshness, result verification and policy authority as separate facts.

## Current path

Confirmed in this checkout, `nl_pipeline.py` emits snapshots from `_emit_job_progress`. They include `phase`, `updated_at`, `models_total` and per-variant status, last step and `steps_completed`. `models_total` counts models in scope at that emission, not total job work. `steps_completed` increments for any non-running terminal step status, so it cannot label successful completion. The producer persists snapshots through `ControlPlaneStore.update_progress_state`. `ControlJobResponse.progress` returns an open string-to-unknown map, and the status route projects the stored job through `get_job_status`.

`useControlJobStatus` fetches that route and polls every three seconds while its cached response state is pending or running. `LaunchedNlRun` requires a fresh scoped recovery attempt, then checks the returned job ID, run ID and kind before rendering. It shows its waiting slot for pending/running, a stopped card for paused/failed/cancelled, and its completed child after the job state is completed. `ControlPreAdmissionRecoveryNotice` has a separate Resume path tied to a validated continuation and originating attempt. A bounded search of dashboard `src` found `PipelineProgressViz` only at its definition and export. Its completed-stage count is an input-only calculation, with no production caller found.

Detailed progress has `consumer_missing` and `surface_missing`; the nested progress map is not a typed stage contract, and a real producer-through-UI progress check is `semantic_test_missing`. Relevant patterns are P01, P02 and P03 for chain, bridge and projection gaps, P04 and P05 for status and authority boundaries, P08 and P09 for freshness and stale notices, plus P10 and P15 for semantic adequacy and candidate authority.

## Evidence and alternatives

Myers's 1985 experiment found that 86.1% of 48 participants liked progress indicators. The paper explains their value as signaling that a request was received and work is underway. Use it to justify a truthful accepted/running signal. Show a completion estimate only when the application can calculate one. [Myers, “The Importance of Percent-Done Progress Indicators”](https://www.cs.cmu.edu/~bam/papers/percentdoneCHI85.pdf)

Harrison, Yeo and Hudson found that animated ribbing could make an unchanged wait feel about 11% shorter. Their result measures perceived duration. It says nothing about how to represent actual work. Avoid ribbing or accelerating motion on a policy run where readers need to judge whether work is genuinely progressing. `AnimatedProgress` interpolates width for 500 ms and checks `useReducedMotion` on mount. Keep only a brief transition after confirmed updates, and ensure reduced-motion removes it. [Harrison et al., “Faster Progress Bars”](https://www.chrisharrison.net/projects/progressbars2/ProgressBarsHarrison.pdf)

WAI-ARIA says to omit `aria-valuenow` for an indeterminate progressbar. It defines `progressbar` as read-only and `status` as polite advisory information, which fits a non-focus-stealing summary that announces meaningful phase changes rather than every poll. [WAI-ARIA progressbar semantics](https://www.w3.org/TR/wai-aria-1.2/#progressbar) · [status role](https://www.w3.org/TR/wai-aria-1.2/#status)

Argo Workflows v4.1.6 defines progress as completed tasks over total tasks and warns that the denominator can increase while a dynamic graph adds nodes. Its controller recalculates progress during reconciliation. This is an operational precedent for exposing scope growth rather than smoothing it away. [Argo v4.1.6 progress model](https://github.com/argoproj/argo-workflows/blob/v4.1.6/docs/progress.md) · [Argo v4.1.6 controller update](https://github.com/argoproj/argo-workflows/blob/v4.1.6/workflow/controller/operator.go#L752-L754)

A single percent hides changing scope. A phase ledger costs more space and keeps known work inspectable. GitLab expands a stage into jobs and exposes retry/cancel on the selected job. A retry creates a new job ID and artifacts, so it is a distinct execution decision. [GitLab pipeline graphs](https://docs.gitlab.com/ci/pipelines/) · [GitLab retry semantics](https://docs.gitlab.com/ci/jobs/#retry-jobs)

## Recommended interaction

Use a persistent header with exact job/run identity, phase, lifecycle state and last server-confirmed update. Show a short phase list. A producer-declared, phase-local denominator may support `completed / total` only when the numerator means verified completed work. Never infer a success count from `steps_completed`. Show scope expansion even if the percentage goes backward. With no denominator, show the phase and an indeterminate indicator without numeric ARIA value. Do not estimate overall percent from phase weights or snapshots.

Represent queued, running, partial, terminal and read-error states with text as well as shape/color. If polling fails, retain the last snapshot with a stale timestamp and offer a status reread. If the job remains `running` but its producer timestamp ages, say “No progress update since …” until a documented, phase-specific liveness threshold supports a stalled diagnosis. `completed` ends execution. A separate result area reports whether output was resolved and verified, and whether its claim remains limited, contested, blocked or publishable. Opening the page and polling remain reads. Leave is safe; an execution Resume appears only when the server supplies the matching validated continuation. A generic retry must never resubmit the policy job.

Adverse case: a stage reports 3/5, then new tasks expand it to 3/9. Keep both snapshots and label the scope change. The job later reports `completed`, but evidence readback is unavailable or contested. The execution row stays complete while result confirmation stays unresolved. This distinguishes worker completion from evidence admission.

The distinguishing acceptance signal is a real persisted producer snapshot consumed by the dashboard, with a changing denominator, a stale/reconnecting read, a partial failure and the completed-but-unverified case. Removing the output verifier must change the result disposition while leaving job completion unchanged. Polling must not mutate the job or create a new attempt. A versioned run-wide denominator whose units cover every relevant phase and map to verified completed work would justify a measured overall completion count. It would still carry no result authority or time estimate.
