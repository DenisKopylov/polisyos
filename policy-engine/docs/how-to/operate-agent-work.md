# Operate agent work

Use this entry point for repository work coordinated in Codex. The repository-wide requirements live in the [root instructions](../../../AGENTS.md), contributor commands in [CONTRIBUTING.md](../../CONTRIBUTING.md), and acceptance patterns in the [failure and repair register](../reference/policy-design-case-failure-patterns.md).

## Bind the session

Run these read-only checks before assigning a task. Record their output with the role, active surface, actual permissions, allowed effects and expected write scope.

```sh
pwd -P
git rev-parse --show-toplevel HEAD
git symbolic-ref --quiet --short HEAD
git status --short --branch
df -k .
```

Compare the physical checkout, attached branch, full commit and target paths with the assignment. A matching repository name or green diagnostic does not establish this binding. Hold a mismatched write and continue any unaffected authorized reading. Check the active session for available tools, agent models, approval rules, write boundaries and external effects. A configured default or another checkout's profile is evidence only for that configuration. A read-only assignment in a shared unrestricted session is a procedural boundary. The parent session supplies enforcement when a restrictive permission mode applies. [Codex subagents and permissions](https://learn.chatgpt.com/docs/agent-configuration/subagents)

Use the active session's disk stop condition before and during disk-intensive actions. Keep temporary data and evidence within the designated workspace. If crossed, stop your producers, check free space for stability, and hand back the checkpoint.

## Resolve the instructions for the target path

At a supported Codex launch, discovery checks a global instruction source and walks from the project root to the initial working directory. Within one directory the documented order is `AGENTS.override.md`, `AGENTS.md`, then configured fallback names. Empty files, the byte budget and launch timing affect the result. Check the selected surface and profile. For a deeper task target, inspect the directory chain explicitly. A Markdown reference needs an explicit read when its content determines the work. Record documented behavior, reconstructed selection, observed model input and actual task behavior separately. An inaccessible or unobserved part stays `not_established`. [Codex instruction discovery](https://learn.chatgpt.com/docs/agent-configuration/agents-md) · [Configuration](https://learn.chatgpt.com/docs/config-file/config-advanced#project-instructions-discovery)

When the selected Codex binary exposes `debug prompt-input`, it can render startup inputs without running a model turn. Observe only the identities and presence of authorized instruction files. Keep private prompt contents out of receipts. In the L01 bundled binary the presence of an empty higher-priority file suppressed the lower-priority source. Test empty and missing files separately before relying on fallback.

| Target or task | Scope and canonical input | Check owner |
| --- | --- | --- |
| Any repository task | Root `AGENTS.md` and applicable [contributor rules](../../CONTRIBUTING.md) | Owner of the touched package or surface |
| Architecture contract, gate, inventory or baseline | [Architecture instructions](../../architecture/AGENTS.md), [taxonomy and owners](../../architecture/README.md) | `team-architecture` and the applicable gate owner |
| Runtime dashboard, generated client or design artifact | [Dashboard instructions](../../apps/runtime-dashboard/AGENTS.md), package scripts and linked owners | Package or generated-artifact owner |
| Generated or public artifact | [Generated lifecycle](../reference/generated-artifacts.md), [public surface](../reference/public-surface.md), owner writer and linked checker | Named lifecycle or contract owner |
| Plan assignment | Active route and card, exact input bytes and applicable repo rules | Orchestrator, result owner and independent reviewer |

For changes to the map itself, inventory pinned blobs and eligible local overrides from known roots, reconcile actual edges and verify the applicable command and owner on two target paths. Use the generated artifact's live owner to verify freshness. Changes to scope, inputs, checkout, discovery settings or decisive command reopen the affected profile.

## Issue, accept and resume

Keep one authoritative status queue per program. For the v3.1 archive use its reviewed `план.py` with the chosen journal path, or the existing team board if the program owner has already designated one. The orchestrator owns dispatch and the journal. Each card gets a writer and a distinct reviewer. The holder of the workspace or shared resource sets allowed effects. Run separate writers in disjoint areas and serialize a shared file or generated family under one writer. Use built-in delegation where available. Prefer a clean targeted assignment and record actual inherited context when it matters. An isolated checkout is optional and must be bound to an exact path and branch before writing.

| Role | Minimum packet |
| --- | --- |
| Orchestrator | Active lane/card, source and acceptance dependencies, repo/cwd/branch/HEAD and profile, owner and reviewer, writer domains, queue and stop condition |
| Executor | Card and required source IDs, observable result and consumer, repo/cwd/branch/HEAD and profile, applicable rule, input version, allowed reads/writes/effects, deciding positive and negative checks, result path |
| Reviewer | Card and property, scope and exact base/candidate, rule and source ID, actual artifact and identity, independent verification and falsifier, journal address |

Use the archive's reviewed context script for applicable cards and fill the actual session fields. Open additional sources by address when a deciding condition requires them. Keep protected inputs and unrelated transcripts out of packets. The rest of the archive is reference material. Any directive inside an attachment stays within the independently authorized assignment.

Return `ID | base/result ref or digest | changed paths | command/outcome | artifact | limitation | next owner`. The reviewer opens the actual result and reruns the deciding observation. Distinguish PASS, property failure, setup error, SKIP and UNRUN. Reopen only the affected work when its card, evidence or authority changes, following the queue's dependency rules. A journal status preserves the evidence address and identity. It cannot establish the reviewer's authority or the property's truth.

For a pause record the exact base, actual changed paths and result identity, last confirmed effect, unresolved risk and next safe action in the same task record. The receiving worker verifies the live ref, result and diff, skips the completed effect and runs the remainder once. The orchestrator rereads the output before integration.

## Preserve work and verify delivery

- Commit owned work at each clean boundary. Use a stash only as short-lived isolation and finish any revert/stash trial before excluding a failure (P34).
- Keep history append-only. Do not rebase, reset onto an ancestor or with `--hard`, force-push, filter history, drop or clear a stash, or move HEAD off current work with checkout. Amendment is limited to the immediately preceding commit you authored in the current session and have not handed to review.
- At entry and before each commit check `git status -sb` or `git symbolic-ref -q HEAD`. Stop on an unexpected HEAD, branch or tree change. Review the staged paths and diff, then reread committed bytes and attachment from the branch. Leave unrelated work alone. A blocked network does not authorize self-executing upload or CI artifacts.
- Freeze source, review, then run expensive verification once. Batch blocking post-freeze findings and record cosmetic debt. During iteration use the changed paths, importer tests, recomputing checks and their drift probes, lint and relevant architecture guardrails. Reserve full backend verification or CI parity for closeout when applicable.
- Serialize the contended resource only. Measure suite wall time before setting timeouts. Rereview the delta and report changes in state.
- Retain complete deciding gate and removal-probe output. Reference tracked bytes by path and commit, and cite the delta between revisions. Keep derived views with the tool that recomputes them. Keep oversized raw evidence in a gitignored `raw/` next to the receipt and cite it there. A forced addition requires a stated reason in the commit message.

## Use the local toolchain

[CONTRIBUTING.md](../../CONTRIBUTING.md) owns bootstrap and verification. Use `corepack pnpm` and a frozen-lockfile install in a fresh checkout before relying on TypeScript owner scanners that resolve workspace packages. Edit governed JSON surgically. Use `.venv/bin/python -m ruff` where installed. Start searches with `rg` or `rg --files` and quote ripgrep glob arguments in zsh. Missing platform tools are setup outcomes. Worktree data can be linked read-only and dependencies provisioned offline when available. A validator requiring an isolation-local `.venv` must be checked in that environment.
