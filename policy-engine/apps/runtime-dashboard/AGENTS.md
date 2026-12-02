# Runtime Dashboard Instructions

Scope: `policy-engine/apps/runtime-dashboard/`. Start with the [dashboard owner
README](README.md) and its source map.

- For UI, charts, typography, or product copy, open the
  [design-system rule](../../.cursor/rules/design-system.mdc) and the sources it
  names for the change. For contrast, use the [brand specification](../../docs/brand/A11Y_CONTRAST.md)
  and the [generated compliance matrix](../../docs/compliance/A11Y_CONTRAST.md).
  From this directory, `corepack pnpm run a11y:contrast` checks the matrix
  and `corepack pnpm run a11y:contrast:write` regenerates it.
- For Runtime API changes, follow the
  [frontend onboarding route](../../docs/how-to/onboarding/frontend-engineer.md).
  Verify the OpenAPI snapshot and client chain before regenerating dashboard types.
  From this directory, use `corepack pnpm run contracts:verify` and
  `corepack pnpm run typecheck` for the affected consumer.
