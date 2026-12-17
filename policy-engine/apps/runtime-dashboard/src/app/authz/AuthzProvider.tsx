import {
  createContext,
  type PropsWithChildren,
  useContext,
  useMemo,
} from "react";
import type { RuntimePermission } from "@polisyos/runtime-api-client";

import { classifyRuntimeApiError, type RuntimeApiErrorKind } from "@/api/http";
import { readAuthMeSessionGeneration, useAuthMe } from "@/api/hooks/useAuthMe";
import {
  deriveCurrentPermissions,
  governedOrganizationPermissions,
} from "@/app/authz/organizationActions";
import type { WorkspaceKey } from "@/app/workspaces";

export type PermissionKey = RuntimePermission;

export const WORKSPACE_PERMISSIONS: Partial<
  Record<WorkspaceKey, PermissionKey>
> = {
  commandCenter: "dashboard.view",
  evidenceFabric: "evidence.view",
  lexKnowledge: "knowledge.view",
  platformHealth: "platform.view",
  runsDecisions: "runs.view",
  scenarioComposer: "runs.launch",
};

export function getWorkspacePermission(workspaceKey: WorkspaceKey) {
  return WORKSPACE_PERMISSIONS[workspaceKey];
}

type AuthzContextValue = {
  can: (permission: PermissionKey) => boolean;
  decision: AuthzDecision;
  hasRole: (role: string) => boolean;
  isWorkspaceAllowed: (workspaceKey: WorkspaceKey) => boolean;
  permissions: Set<string>;
  roles: Set<string>;
  status: "error" | "loading" | "ready" | "unverified";
  sessionGeneration: number | null;
  errorKind: RuntimeApiErrorKind | null;
  user: ReturnType<typeof useAuthMe>["data"];
};

const verifiedAuthzDecisionBrand: unique symbol = Symbol(
  "verified-authz-decision",
);

type UnknownAuthzDecision = Readonly<{
  kind: "unknown";
}>;

export type VerifiedAuthzDecision = Readonly<{
  [verifiedAuthzDecisionBrand]: true;
  can: (permission: PermissionKey) => boolean;
  isWorkspaceAllowed: (workspaceKey: WorkspaceKey) => boolean;
  kind: "verified";
}>;

export type AuthzDecision = UnknownAuthzDecision | VerifiedAuthzDecision;

const UNKNOWN_AUTHZ_DECISION: UnknownAuthzDecision = Object.freeze({
  kind: "unknown",
});

function issueVerifiedAuthzDecision(
  can: VerifiedAuthzDecision["can"],
  isWorkspaceAllowed: VerifiedAuthzDecision["isWorkspaceAllowed"],
): VerifiedAuthzDecision {
  return Object.freeze({
    [verifiedAuthzDecisionBrand]: true as const,
    can,
    isWorkspaceAllowed,
    kind: "verified",
  });
}

const AuthzContext = createContext<AuthzContextValue | null>(null);

export function AuthzProvider({ children }: PropsWithChildren) {
  const authMeQuery = useAuthMe(true);
  const observedGeneration = readAuthMeSessionGeneration(authMeQuery.data);
  const identityReady =
    authMeQuery.isSuccess &&
    !authMeQuery.isFetching &&
    !authMeQuery.isPaused &&
    observedGeneration !== null;
  const identityStatus: AuthzContextValue["status"] = authMeQuery.isPaused
    ? "unverified"
    : authMeQuery.isError
      ? "error"
      : identityReady
        ? "ready"
        : "loading";
  const errorKind =
    identityStatus === "error"
      ? classifyRuntimeApiError(authMeQuery.error)
      : null;
  const user = identityReady ? authMeQuery.data : undefined;
  const permissions = useMemo(() => deriveCurrentPermissions(user), [user]);
  const roles = useMemo(() => new Set(user?.roles ?? []), [user?.roles]);

  const value = useMemo<AuthzContextValue>(() => {
    const can: AuthzContextValue["can"] = (permission) =>
      permissions.has(permission);
    const isWorkspaceAllowed: AuthzContextValue["isWorkspaceAllowed"] = (
      workspaceKey,
    ) => {
      if (identityStatus !== "ready") {
        return false;
      }
      const permission = WORKSPACE_PERMISSIONS[workspaceKey];
      return permission ? permissions.has(permission) : true;
    };
    return {
      can,
      decision:
        identityStatus === "ready"
          ? issueVerifiedAuthzDecision(can, isWorkspaceAllowed)
          : UNKNOWN_AUTHZ_DECISION,
      hasRole: (role) => roles.has(role),
      isWorkspaceAllowed,
      permissions,
      roles,
      status: identityStatus,
      sessionGeneration: identityReady ? observedGeneration : null,
      errorKind,
      user,
    };
  }, [
    errorKind,
    identityReady,
    identityStatus,
    observedGeneration,
    permissions,
    roles,
    user,
  ]);

  return (
    <AuthzContext.Provider value={value}>{children}</AuthzContext.Provider>
  );
}

export function useAuthz() {
  const context = useContext(AuthzContext);
  if (!context) {
    throw new Error("useAuthz must be used within an AuthzProvider");
  }
  return context;
}

export function useMaybeAuthz() {
  return useContext(AuthzContext);
}

export function useAuthzDecision(): AuthzDecision {
  return useContext(AuthzContext)?.decision ?? UNKNOWN_AUTHZ_DECISION;
}

export function usePermission(permission: PermissionKey) {
  const { can } = useAuthz();
  return can(permission);
}

export function useReviewCollaborationEnabled() {
  const authz = useAuthz();
  const reviewIsGoverned = governedOrganizationPermissions(authz.user).has(
    "runs.review",
  );
  return (
    authz.status === "ready" &&
    authz.user?.feature_overrides?.enableReviewCollaboration === true &&
    (!reviewIsGoverned || authz.can("runs.review"))
  );
}
