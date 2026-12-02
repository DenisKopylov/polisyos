import { useMemo } from "react";
import type { QueryKey } from "@tanstack/react-query";

import {
  AuthSessionChangedError,
  readAuthSessionGeneration,
  readAuthSessionState,
} from "@/app/auth/authSession";
import { useMaybeAuthz } from "@/app/authz/AuthzProvider";

type ArtifactReadScope = Readonly<{
  generation: number;
  tenantId: string;
  cellId: string | null;
  userId: string;
  principalType: string;
  mfaVerified: boolean;
  roles: readonly string[];
  permissions: readonly string[];
}>;

/** Return the verified Runtime identity that may own an artifact read. */
export function useArtifactReadScope(): ArtifactReadScope | null {
  const authz = useMaybeAuthz();
  const generation = readAuthSessionGeneration();
  const user =
    authz?.status === "ready" &&
    authz.sessionGeneration === generation &&
    readAuthSessionState().status !== "expired"
      ? authz.user
      : undefined;

  return useMemo(() => {
    if (!user?.tenant_id || !user.user_id) return null;
    return {
      generation,
      tenantId: user.tenant_id,
      cellId: user.cell_id ?? null,
      userId: user.user_id,
      principalType: user.principal_type,
      mfaVerified: user.mfa_verified,
      roles: [...user.roles].sort(),
      permissions: [...user.permissions].sort(),
    };
  }, [generation, user]);
}

/** Preserve the artifact prefix and bind the cached view to its reader. */
export function scopedArtifactReadKey(
  queryKey: QueryKey,
  owner: ArtifactReadScope | null,
) {
  return [...queryKey, { owner }] as const;
}

/** Require a current reader before a request and after response decoding. */
export async function readInArtifactScope<T>(
  owner: ArtifactReadScope | null,
  read: () => Promise<T>,
): Promise<T> {
  const requireCurrentSession = () => {
    if (
      owner === null ||
      owner.generation !== readAuthSessionGeneration() ||
      readAuthSessionState().status === "expired"
    ) {
      throw new AuthSessionChangedError();
    }
  };
  requireCurrentSession();
  return read().finally(requireCurrentSession);
}
