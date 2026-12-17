import type { ReviewResourceBinding } from "./types";

const UNSUPPORTED_SELECTOR_ALIASES = [
  "grant_id",
  "grantId",
  "resourceId",
  "reviewGrantId",
] as const;

export type ReviewResourceSelection =
  | { kind: "bound"; resourceBinding: ReviewResourceBinding }
  | { kind: "invalid" }
  | { kind: "unbound" };

export function parseReviewResourceSelection(
  searchParams: URLSearchParams,
): ReviewResourceSelection {
  const grantIds = searchParams.getAll("review_grant_id");
  const resourceIds = searchParams.getAll("resource_id");
  const audiences = searchParams.getAll("audience");
  const grantId = grantIds[0];
  const resourceId = resourceIds[0];
  const audience = audiences[0];
  const hasExactSelector = [grantIds, resourceIds, audiences].some(
    (values) => values.length > 0,
  );
  const hasUnsupportedAlias = UNSUPPORTED_SELECTOR_ALIASES.some((key) =>
    searchParams.has(key),
  );

  if (hasUnsupportedAlias) {
    return { kind: "invalid" };
  }
  if (!hasExactSelector) {
    return { kind: "unbound" };
  }
  if (
    grantIds.length !== 1 ||
    resourceIds.length !== 1 ||
    audiences.length !== 1 ||
    !grantId ||
    !/^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$/u.test(grantId) ||
    !resourceId ||
    resourceId !== resourceId.trim() ||
    resourceId.length > 512 ||
    !audience ||
    audience !== audience.trim() ||
    audience.length > 512
  ) {
    return { kind: "invalid" };
  }

  return {
    kind: "bound",
    resourceBinding: {
      audience,
      grantId,
      resourceId,
    },
  };
}

export function buildGovernanceReviewId(runId: string) {
  return `run:${runId}:governance`;
}

export function buildPromotionReviewId(runId: string, promotionId: string) {
  return `run:${runId}:promotion:${promotionId}`;
}
