import { LOGIN_PATH, LOGIN_URL } from "@/shared/lib/constants";

import type { LoginRedirectReason } from "./searchParams";

export type LoginNavigationMode = "document" | "spa";

export type LoginNavigationTarget = {
  href: string;
  mode: LoginNavigationMode;
  usesDedicatedLogin: boolean;
};

function normalizeNextPath(nextPath: string): string {
  const trimmed = nextPath.trim();
  return trimmed.length > 0 ? trimmed : "/";
}

export function buildLoginNavigationTarget(
  nextPath: string,
  loginUrl = LOGIN_URL,
  loginPath = LOGIN_PATH,
  reason?: LoginRedirectReason,
): LoginNavigationTarget {
  const normalizedNext = normalizeNextPath(nextPath);
  const search = new URLSearchParams({ next: normalizedNext });
  if (reason) search.set("reason", reason);

  if (loginUrl === loginPath) {
    return {
      href: `${loginPath}?${search.toString()}`,
      mode: "spa",
      usesDedicatedLogin: false,
    };
  }

  if (loginUrl.startsWith("/")) {
    return {
      href: `${loginUrl}?${search.toString()}`,
      mode: "document",
      usesDedicatedLogin: true,
    };
  }

  const url = new URL(loginUrl);
  url.searchParams.set("next", normalizedNext);
  if (reason) url.searchParams.set("reason", reason);
  return {
    href: url.toString(),
    mode: "document",
    usesDedicatedLogin: true,
  };
}
