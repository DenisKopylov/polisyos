import { z } from "zod";

import { createAuthorityLocalStateFamily } from "@/app/offline/authorityLocalState";

const choiceSchema = z
  .object({
    comparison: z.string().min(1),
    manifest: z.string().min(1),
    strategy: z.string().min(1),
  })
  .strict();

export type RolloutChoice = z.infer<typeof choiceSchema>;

export const rolloutChoice = createAuthorityLocalStateFamily<
  "case-rollout-choice",
  RolloutChoice | null
>({
  clock: () => new Date(),
  codec: {
    decode: (value): RolloutChoice | null =>
      choiceSchema.safeParse(value).data ?? null,
    encode: (choice: RolloutChoice | null) => choice,
  },
  family: "case-rollout-choice",
  storage: () => globalThis.localStorage,
  ttlMs: 24 * 60 * 60 * 1_000,
  version: 1,
});
