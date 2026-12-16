# Runtime Reference Shell

## Purpose

`runtime-reference-shell` is a static diagnostics UI for Runtime API v1. It is
useful when you need a fast manual read-path check without starting the full
dashboard toolchain. Serve the shell and shared client, set the runtime base URL,
and inspect runs, timelines, node debug payloads, and artifact responses.

This package is intentionally narrow. It is not the product UI and it does not
cover the dashboard's full control-plane surface.

## Where to Start

- Static document and page layout:
  [`index.html`](index.html)

- Browser logic and API bindings:
  [`app.js`](app.js), [node duration display](nodeGraphPresentation.js), and
  [projection checks](governedProjectionProof.js)

- Styling and responsive layout:
  [`styles.css`](styles.css)

- Generated API dependency:
  [`../../packages/runtime-api-client/canonicalRuntimeApiClient.js`](../../packages/runtime-api-client/canonicalRuntimeApiClient.js)

## Public Entrypoints

- Page entry: [`index.html`](index.html)
- UI bootstrap and event wiring: [`app.js`](app.js)
- Imported API client:
  [`../../packages/runtime-api-client/canonicalRuntimeApiClient.js`](../../packages/runtime-api-client/canonicalRuntimeApiClient.js)

- Default runtime base URL in [`app.js`](app.js): `http://127.0.0.1:8000`

## Dependencies

- Depends on:
  [`../../packages/runtime-api-client/`](../../packages/runtime-api-client/README.md),
  a browser with `fetch`, a static file server, and a reachable Runtime API

- Depended on by:
  manual diagnostics, post-regeneration smoke checks for the generated client,
  and contributors who need an API-only fallback when the full dashboard is not
  the right tool

## Common Commands

- `corepack pnpm --filter @polisyos/runtime-reference-shell run lint`
  `smoke-tested 2026-04-23`

- `corepack pnpm --filter @polisyos/runtime-reference-shell run format:check`
  `smoke-tested 2026-04-23`

- `corepack pnpm --filter @polisyos/runtime-reference-shell run typecheck`
  `smoke-tested 2026-04-23`

- `corepack pnpm --filter @polisyos/runtime-reference-shell run check:architecture`
  `smoke-tested 2026-04-23`

- From `policy-engine/`, serve the shell and shared client under their original
  relative paths. The temporary directory contains only the static files.

  ```sh
  static_root=$(mktemp -d) &&
    mkdir -p "$static_root/apps/runtime-reference-shell" "$static_root/packages/runtime-api-client" &&
    cp apps/runtime-reference-shell/index.html apps/runtime-reference-shell/styles.css apps/runtime-reference-shell/*.js "$static_root/apps/runtime-reference-shell/" &&
    cp packages/runtime-api-client/canonicalRuntimeApiClient.js "$static_root/packages/runtime-api-client/" &&
    python3 -m http.server 4173 --bind 127.0.0.1 --directory "$static_root"
  ```

- Launch the Runtime API with the local command documented in
  [`../README.md`](../README.md)
  `conceptual/manual; keep the shell pointed at a reachable Runtime API base URL`

## Test And Verification

- `corepack pnpm --filter @polisyos/runtime-reference-shell run lint`
  `smoke-tested 2026-04-23`

- `corepack pnpm --filter @polisyos/runtime-reference-shell run format:check`
  `smoke-tested 2026-04-23`

- `corepack pnpm --filter @polisyos/runtime-reference-shell run typecheck`
  `smoke-tested 2026-04-23`

- `corepack pnpm --filter @polisyos/runtime-reference-shell run check:architecture`
  `smoke-tested 2026-04-23`

- Check both `curl -I http://127.0.0.1:4173/apps/runtime-reference-shell/index.html`
  and `curl -I http://127.0.0.1:4173/packages/runtime-api-client/canonicalRuntimeApiClient.js`
  while the static server is running.

- Open `http://127.0.0.1:4173/apps/runtime-reference-shell/`, set `API Base URL`, and load `Run List`
  `conceptual/manual`

- After Runtime API changes, re-run the generated client checks in
  [`../../packages/runtime-api-client/README.md`](../../packages/runtime-api-client/README.md)
  `conceptual/manual`

## Reference Docs

- [`../README.md`](../README.md)
- [`../../packages/runtime-api-client/README.md`](../../packages/runtime-api-client/README.md)
- [`../../docs/reference/api/index.md`](../../docs/reference/api/index.md)
- [`../../docs/reference/api/runs.md`](../../docs/reference/api/runs.md)
- [`../../docs/reference/api/artifacts.md`](../../docs/reference/api/artifacts.md)

Last updated: 2026-04-23
