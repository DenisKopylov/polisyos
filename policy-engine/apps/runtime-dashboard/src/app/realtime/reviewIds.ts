import type { ReviewResourceBinding } from "./types";

const selectorFields: Readonly<
  Record<
    keyof ReviewResourceBinding,
    { parameter: string; rejected: readonly string[] }
  >
> = {
  grantId: {
    parameter: "review_grant_id",
    rejected: ["grant_id", "grantId", "reviewGrantId"],
  },
  resourceId: { parameter: "resource_id", rejected: ["resourceId"] },
  audience: { parameter: "audience", rejected: [] },
};

export type ReviewResourceSelection =
  | { kind: "bound"; resourceBinding: ReviewResourceBinding }
  | { kind: "invalid" }
  | { kind: "unbound" };

export function parseReviewResourceSelection(
  searchParams: URLSearchParams,
): ReviewResourceSelection {
  const grantIds = searchParams.getAll(selectorFields.grantId.parameter);
  const resourceIds = searchParams.getAll(selectorFields.resourceId.parameter);
  const audiences = searchParams.getAll(selectorFields.audience.parameter);
  const grantId = grantIds[0];
  const resourceId = resourceIds[0];
  const audience = audiences[0];
  const hasExactSelector = [grantIds, resourceIds, audiences].some(
    (values) => values.length > 0,
  );
  const hasUnsupportedAlias = Object.values(selectorFields).some(
    ({ rejected }) => rejected.some((alias) => searchParams.has(alias)),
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
