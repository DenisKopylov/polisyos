import { z } from "zod";

import {
  buildSearchHref,
  parseSearchParamsWithSchema,
} from "@/shared/lib/searchParams";

export const LOGIN_REDIRECT_REASONS = [
  "runtime_unauthorized",
  "auth_refresh_failed",
] as const;

export type LoginRedirectReason = (typeof LOGIN_REDIRECT_REASONS)[number];

const loginSearchSchema = z.object({
  next: z.string().trim().min(1).optional().catch(undefined),
  reason: z.enum(LOGIN_REDIRECT_REASONS).optional().catch(undefined),
});

export type LoginSearchParams = z.infer<typeof loginSearchSchema> & {
  next: string;
};

export function parseLoginSearchParams(
  input: string | URLSearchParams | URL,
): LoginSearchParams {
  const parsed = parseSearchParamsWithSchema(loginSearchSchema, input);
  return {
    next:
      parsed.next &&
      parsed.next.startsWith("/") &&
      !parsed.next.startsWith("//")
        ? parsed.next
        : "/",
    ...(parsed.reason ? { reason: parsed.reason } : {}),
  };
}

export function buildLoginHref(search?: Partial<LoginSearchParams>) {
  return buildSearchHref("/login", {
    next: search?.next ?? "/",
  });
}
