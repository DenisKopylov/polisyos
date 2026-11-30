# Runtime Dashboard

## Purpose

`runtime-dashboard` is the main operator-facing React/Vite application for
Runtime API v1. Its job is to turn the runtime OpenAPI contract into a typed UI
for runs, artifacts, evidence, Lex/knowledge, platform posture, and control
flows without bypassing backend boundaries.

This package is the canonical frontend surface in the repository. If you are
changing dashboard behavior, start here before looking at the static reference
shell.

## Where to Start

- Browser bootstrap:
  [`src/main.tsx`](src/main.tsx)

- App shell and providers:
  [`src/app/App.tsx`](src/app/App.tsx),
  [`src/app/providers/AppProviders.tsx`](src/app/providers/AppProviders.tsx)

- Router and route manifest:
  [`src/app/routes/AppRouter.tsx`](src/app/routes/AppRouter.tsx),
  [`src/app/routes/routes.tsx`](src/app/routes/routes.tsx)

- Workspace registry and bootstrap queries:
  [`src/app/workspaces.ts`](src/app/workspaces.ts)

- API transport and generated types:
  [`src/api/client.ts`](src/api/client.ts),
  [`src/api/http.ts`](src/api/http.ts),
  [`src/api/types.ts`](src/api/types.ts)

- Source-level module map:
  [`src/README.md`](src/README.md)

## Public Entrypoints

- Browser entry: [`src/main.tsx`](src/main.tsx)
- App shell: [`src/app/App.tsx`](src/app/App.tsx)
- Route tree: [`src/app/routes/routes.tsx`](src/app/routes/routes.tsx)
- Workspace definitions: [`src/app/workspaces.ts`](src/app/workspaces.ts)
- Runtime HTTP transport:
  [`src/api/client.ts`](src/api/client.ts),
  [`src/api/http.ts`](src/api/http.ts)

- Generated API types:
  [`src/api/types.ts`](src/api/types.ts)

- API type generation:
  [`scripts/generate-api-client.sh`](scripts/generate-api-client.sh)

## Dependencies

- Depends on:
  [`../../schemas/runtime_api_v1.openapi.json`](../../schemas/runtime_api_v1.openapi.json),
  [`../../src/polisyos/runtime/http/`](../../src/polisyos/runtime/http/),
  Node.js 22, pnpm, Playwright/Vitest toolchain, and the Runtime API availability
  model documented in the API reference

- Depended on by:
  operator workflows, frontend onboarding, Playwright journeys under
  [`e2e/`](e2e/), Vitest suites under [`src/test/`](src/test/), and frontend API
  drift checks

## Common Commands

- `pnpm install --frozen-lockfile`
  `conceptual/manual; use on a clean checkout to install dependencies`

- `pnpm run generate:api`
  `smoke-tested 2026-04-17`

- `pnpm run dev`
  `conceptual/manual; requires Runtime API at 127.0.0.1:8000 or VITE_RUNTIME_API_URL`

- `pnpm run preview`
  `conceptual/manual; use after pnpm run build`

- `pnpm run build`
  `conceptual/manual; production build plus postbuild security artifacts`

- `pnpm run lint`
  `conceptual/manual; local editing loop`

## Test And Verification

- `pnpm run typecheck`
  `smoke-tested 2026-04-17`

- `pnpm run test:contracts`
  `smoke-tested 2026-04-17`

- `pnpm run check:architecture`
  `smoke-tested 2026-04-17; currently fails on existing layer-boundary violations in app/shared -> features imports`

- `pnpm run test:components`
  `conceptual/manual; broader Vitest component coverage`

- `pnpm run test:journeys:smoke`
  `conceptual/manual; requires Playwright browsers and a running app/runtime stack`

- `pnpm run test:visual`
  `conceptual/manual; heavier visual regression pass`

## Reference Docs

- [`src/README.md`](src/README.md)
- [`../../docs/how-to/onboarding/frontend-engineer.md`](../../docs/how-to/onboarding/frontend-engineer.md)
- [`../../docs/reference/api/index.md`](../../docs/reference/api/index.md)
- [`../../docs/reference/api/control.md`](../../docs/reference/api/control.md)
- [`../../docs/reference/api/runs.md`](../../docs/reference/api/runs.md)
- [`../../docs/reference/api/artifacts.md`](../../docs/reference/api/artifacts.md)
- [`../../docs/reference/operations/observability-topology.md`](../../docs/reference/operations/observability-topology.md)

Last updated: 2026-11-30

## Acquisition history v3 rollout

The validator accepts the separate v3 retained-evaluation variant alongside
legacy history. The run overview shows the newly admitted source and original
evaluation source/occurrence separately and withholds malformed v3 rows. This
historical decision does not establish currentness or publication authority.
Regenerate Runtime OpenAPI, the runtime client and dashboard API types together
before rollout; strict older clients do not understand this new union member.
The display fixtures are wire-contract examples, not Runtime verifier evidence.

## Native predictive-calibration projection

The predictive-calibration response validator accepts association versions v2–v5.
The v5 unavailable-source variant carries `backtest_source_not_established`, an
entirely null observed-value tuple, limited suitability, blocked S10 calibration
and forecast tiers, and the matching limitation ref. The overview displays this
as unavailable evidence; it must not turn absent observations into a zero hit
rate or a successful calibration. Populated observations still require a complete
numerator/denominator/rate tuple. Selected value-profile and forecast-member refs
travel together with their exact manifest-profile identity.

The generated API types, validator, hook parsing tests, and overview tests are
companions to the Runtime/OpenAPI contract. These UI checks establish wire
handling and presentation only. Association refs and displayed diagnostics do
not establish producer authenticity, scientific calibration, issuer authority,
source currentness, or permission to publish. See the
[persisted-artifact compatibility runbook](../../docs/runbooks/e02-persisted-artifact-compatibility.md)
for legacy association refusal and an intentional new diagnostic.

## Generated transport and fresh read boundaries

The server-owned Runtime OpenAPI document generates the canonical TypeScript
and JavaScript client in `packages/runtime-api-client` and the dashboard's
`src/api/types.ts`. The dashboard sends typed requests through `openapi-fetch`
and `authAwareRuntimeFetch`, then checks sensitive responses with its runtime
validators. Hook-local selected-reference types narrow a request where the
generated type is less specific; they do not issue a server grant or replace
the OpenAPI contract. Regenerate the full client family from OpenAPI when that
contract changes, and use `check_runtime_api_contract.py` to detect byte drift.

Production transport modules consume generated API shapes and shared domain
parsers. `pnpm check:architecture` checks this boundary in both runtime imports
and TypeScript type references. Colocated API unit tests can mount feature
consumers through the project's configured test scope.

Run-scoped temporal controls read capabilities for the selected run. The
timeline displays recorded event occurrences. Selecting a source-valid marker
uses its explicit validity coordinate and preserves the independently selected
transaction coordinate. The first request after navigation uses the new URL
scope, including an absent transaction coordinate when the URL omits it.

Before a billable natural-language launch, the dashboard records the caller
scope, request-body digest, and idempotency key in IndexedDB. An unresolved
launch can reuse that key only for the same request. After a lost response,
automatic recovery reads the server attempt by its opaque ID or key and
retries transient reads; it does not submit another launch. A missing lookup
does not prove that no attempt was created. The recovery notice offers a run
link only after the server reports admission, the matching natural-language
job is complete, and a fresh run-detail read confirms the caller's tenant,
cell, and job. A denied or unverified read leaves the working draft in place
without presenting the old run as current.

The report route checks `runs.review`, resolves a current-run alias through
the Runtime API, and fetches the run-paper packet with a policy that does not
retain authority data after a failed refresh. The artifact inspector requests
the selected manifest profile for manifest and content reads, checks that the
resolved views agree, and withdraws a cached preview after a current 401,
403, 404, or relevant integrity/admission 409. The predictive-calibration
reader validates each run GET response and rejects an incomplete selected Core
manifest reference; an explicit write invalidates that reader. These views
present the Runtime owner's status and limitations rather than promoting UI
cache entries into evidence.

Run Detail shares one authority-values response between the scientific-depth
and authority panels. A current `auth/me` response must verify the browser
session before the dashboard requests authority values for the selected tenant,
cell, and run. Replacing the session clears the previous view while the new
identity is verified. If access expires or a refresh reports that the selected
source is unavailable, the panels withhold the previous numerical details.
When the Runtime returns finite stress evidence, the scientific-depth panel
shows the selected scenarios, objective threshold, and recomputed Level 5
fraction. The authority panel still displays the status the server returned
for each authority value, including a refusal to rank when applicable.

The scientific-depth panel shows a selected binary TMLE sensitivity result
when the run response includes its supported risk-ratio profile. The section
identifies the method and scale, shows the reported risk ratio and E-value,
and labels the result as a diagnostic candidate. It uses the shared request
above and clears the values while the selected evidence is being refreshed.
