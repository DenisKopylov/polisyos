import { lazy } from "react";
import {
  isRouteErrorResponse,
  useRouteError,
  type RouteObject,
} from "react-router-dom";

import { isRuntimeApiRequestError } from "@/api/http";
import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import type { AppRouteModule } from "@/app/routes/contracts";
import { loadEvidenceWorkspace } from "@/app/routes/loaders";
import { RouteErrorElement } from "@/app/routes/RouteErrorElement";
import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import {
  buildEvidenceHref,
  parseEvidenceSearchParams,
  type EvidenceSearchParams,
} from "@/features/evidence/domain/searchParams";

const EvidenceFabricPage = lazy(
  () => import("@/features/evidence/routes/EvidenceFabricPage"),
);
const SourceClaimsPanel = lazy(() =>
  import("@/features/evidence/components/SourceClaimsPanel").then((module) => ({
    default: module.SourceClaimsPanel,
  })),
);

function EvidenceRouteError() {
  const error = useRouteError();
  const authz = useMaybeAuthz();
  if (
    !(isRouteErrorResponse(error) || isRuntimeApiRequestError(error)) ||
    error.status !== 403
  ) {
    throw error;
  }

  const reader =
    authz?.status === "ready" &&
    authz.decision.kind === "verified" &&
    authz.user?.principal_type === "user" &&
    Boolean(authz.user.cell_id) &&
    typeof authz.sessionGeneration === "number" &&
    authz.decision.can("runs.review");

  return (
    <>
      <RouteErrorElement />
      {reader ? (
        <WorkspaceBoundary workspaceKey="evidenceFabric">
          <SourceClaimsPanel />
        </WorkspaceBoundary>
      ) : null}
    </>
  );
}

export const evidenceRouteHandle = {
  buildHref: buildEvidenceHref,
  parseSearch: parseEvidenceSearchParams,
  prefetch: [
    "capabilities",
    "connectors",
    "sourceProfiles",
    "dataIndexStats",
    "dataPromotionCandidates",
  ],
  routeId: "evidence.fabric",
  workspaceKey: "evidenceFabric",
} satisfies AppRouteModule<EvidenceSearchParams>["handle"];

export const evidenceRouteModule = {
  Component: EvidenceFabricPage,
  handle: evidenceRouteHandle,
  loader: loadEvidenceWorkspace,
  path: "evidence",
} satisfies AppRouteModule<EvidenceSearchParams>;

export const evidenceRoute: RouteObject = {
  path: evidenceRouteModule.path,
  loader: loadEvidenceWorkspace,
  handle: evidenceRouteHandle,
  errorElement: <EvidenceRouteError />,
  element: (
    <WorkspaceBoundary workspaceKey="evidenceFabric">
      <EvidenceFabricPage />
    </WorkspaceBoundary>
  ),
};
