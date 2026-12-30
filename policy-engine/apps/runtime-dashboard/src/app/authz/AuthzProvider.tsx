import {
  createContext,
  type PropsWithChildren,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import type { RuntimePermission } from "@polisyos/runtime-api-client";

import { scheduleClockBoundary } from "@/shared/lib/domain/temporal";
import { classifyRuntimeApiError, type RuntimeApiErrorKind } from "@/api/http";
import { readAuthMeSessionGeneration, useAuthMe } from "@/api/hooks/useAuthMe";
import {
  deriveCurrentPermissions,
  governedOrganizationPermissions,
  hasCurrentExactGrantAtCurrentTime,
  nextOrganizationAppointmentBoundary,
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
  currentTime: number;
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
  const [currentTime, setCurrentTime] = useState(() => Date.now());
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
  useEffect(() => {
    if (
      governedOrganizationPermissions(user).size === 0 ||
      nextOrganizationAppointmentBoundary(user, currentTime) === null
    ) {
      return;
    }
    setCurrentTime((observed) => Math.max(observed, Date.now()));
  }, [user]);
  useEffect(() => {
    const refreshClock = () =>
      setCurrentTime((observed) => Math.max(observed, Date.now()));
    const refreshWhenVisible = () => {
      if (document.visibilityState === "visible") refreshClock();
    };
    const boundary = nextOrganizationAppointmentBoundary(user, currentTime);
    const cancelBoundary =
      boundary === null
        ? undefined
        : scheduleClockBoundary(boundary, refreshClock);

    window.addEventListener("focus", refreshClock);
    window.addEventListener("pageshow", refreshClock);
    document.addEventListener("visibilitychange", refreshWhenVisible);
    return () => {
      window.removeEventListener("focus", refreshClock);
      window.removeEventListener("pageshow", refreshClock);
      document.removeEventListener("visibilitychange", refreshWhenVisible);
      cancelBoundary?.();
    };
  }, [currentTime, user]);
  const governedPermissions = useMemo(
    () => governedOrganizationPermissions(user),
    [user],
  );
  const permissions = useMemo(
    () => deriveCurrentPermissions(user, currentTime),
    [currentTime, user],
  );
  const roles = useMemo(() => new Set(user?.roles ?? []), [user?.roles]);

  const value = useMemo<AuthzContextValue>(() => {
    const can: AuthzContextValue["can"] = (permission) => {
      if (!permissions.has(permission)) return false;
      if (!governedPermissions.has(permission)) return true;
      return hasCurrentExactGrantAtCurrentTime(user, permission, currentTime);
    };
    const isWorkspaceAllowed: AuthzContextValue["isWorkspaceAllowed"] = (
      workspaceKey,
    ) => {
      if (identityStatus !== "ready") {
        return false;
      }
      const permission = WORKSPACE_PERMISSIONS[workspaceKey];
      return permission ? can(permission) : true;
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
      currentTime,
      errorKind,
      user,
    };
  }, [
    errorKind,
    identityReady,
    identityStatus,
    currentTime,
    governedPermissions,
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
