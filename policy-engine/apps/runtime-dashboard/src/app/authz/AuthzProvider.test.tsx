import { render, screen } from "@testing-library/react";
import { RuntimeApiRequestError } from "@/api/http";
import { readAuthSessionGeneration } from "@/app/auth/authSession";

const { useAuthMeMock } = vi.hoisted(() => ({
  useAuthMeMock: vi.fn(),
}));

vi.mock("@/api/hooks/useAuthMe", () => ({
  readAuthMeSessionGeneration: (identity: unknown) =>
    identity ? readAuthSessionGeneration() : null,
  useAuthMe: () => useAuthMeMock(),
}));

import {
  AuthzProvider,
  useAuthz,
  useAuthzDecision,
  useReviewCollaborationEnabled,
} from "@/app/authz/AuthzProvider";

const authenticatedPrincipal = {
  meta: {
    generated_at: "2026-08-09T00:00:00Z",
    request_id: "authz-provider-test",
    source_kinds: [],
  },
  user_id: "analyst-a",
  display_name: "Analyst A",
  tenant_id: "tenant-a",
  principal_type: "user" as const,
  cell_id: "cell-a",
  roles: ["analyst"],
  permissions: ["runs.launch", "dashboard.view"],
  mfa_verified: true,
  feature_overrides: { enableReviewCollaboration: true },
};

function AuthorityProbe() {
  const authz = useAuthz();
  const decision = useAuthzDecision();
  const collaborationEnabled = useReviewCollaborationEnabled();

  return (
    <output>
      {JSON.stringify({
        canLaunch: authz.can("runs.launch"),
        workspaceAllowed: authz.isWorkspaceAllowed("scenarioComposer"),
        mfaVerified: authz.user?.mfa_verified === true,
        collaborationEnabled,
        decisionCanLaunch:
          decision.kind === "verified" && decision.can("runs.launch"),
        decisionFrozen: Object.isFrozen(decision),
        decisionKind: decision.kind,
        decisionSymbols: Object.getOwnPropertySymbols(decision).length,
        status: authz.status,
        errorKind: authz.errorKind,
        userId: authz.user?.user_id ?? null,
      })}
    </output>
  );
}

function renderAuthz() {
  const view = render(
    <AuthzProvider>
      <AuthorityProbe />
    </AuthzProvider>,
  );
  return {
    readAuthority: () =>
      JSON.parse(screen.getByRole("status").textContent ?? "{}"),
    unmount: view.unmount,
  };
}

describe("AuthzProvider", () => {
  afterEach(() => {
    useAuthMeMock.mockReset();
  });

  it("test_authz_provider_denies_loading_error_malformed_401_prior_user_and_tenant_switch_identity", () => {
    for (const { label, query, expectedStatus } of [
      {
        label: "loading without identity",
        query: {
          data: undefined,
          isError: false,
          isLoading: true,
          isFetching: true,
        },
        expectedStatus: "loading",
      },
      {
        label: "401 or malformed identity error",
        query: {
          data: authenticatedPrincipal,
          isError: true,
          isLoading: false,
          isFetching: false,
        },
        expectedStatus: "error",
      },
      {
        label: "prior user and tenant data retained during refetch",
        query: {
          data: authenticatedPrincipal,
          isError: false,
          isLoading: false,
          isFetching: true,
          isSuccess: true,
        },
        expectedStatus: "loading",
      },
    ]) {
      useAuthMeMock.mockReturnValue(query);
      const { readAuthority, unmount } = renderAuthz();

      expect({ authority: readAuthority(), label }).toMatchObject({
        authority: {
          canLaunch: false,
          workspaceAllowed: false,
          mfaVerified: false,
          collaborationEnabled: false,
          decisionCanLaunch: false,
          decisionFrozen: true,
          decisionKind: "unknown",
          decisionSymbols: 0,
          status: expectedStatus,
          errorKind: expectedStatus === "error" ? "unknown" : null,
          userId: null,
        },
        label,
      });
      unmount();
    }
  });

  it("uses a settled validated identity for generated permissions", () => {
    useAuthMeMock.mockReturnValue({
      data: authenticatedPrincipal,
      isError: false,
      isLoading: false,
      isFetching: false,
      isSuccess: true,
    });

    const { readAuthority } = renderAuthz();

    expect(readAuthority()).toMatchObject({
      canLaunch: true,
      workspaceAllowed: true,
      mfaVerified: true,
      collaborationEnabled: true,
      decisionCanLaunch: true,
      decisionFrozen: true,
      decisionKind: "verified",
      decisionSymbols: 1,
      status: "ready",
      errorKind: null,
      userId: "analyst-a",
    });
  });

  it("classifies auth endpoint failures from their typed HTTP status", () => {
    for (const { status, expectedKind, message } of [
      {
        status: 401,
        expectedKind: "auth",
        message: "unauthenticated",
      },
      {
        status: 403,
        expectedKind: "forbidden",
        message: "forbidden",
      },
      {
        status: 0,
        expectedKind: "network",
        message: "server said 403, but the connection failed",
      },
      {
        status: 408,
        expectedKind: "transient",
        message: "request timed out",
      },
    ]) {
      useAuthMeMock.mockReturnValue({
        data: undefined,
        error: new RuntimeApiRequestError(null, status, message),
        isError: true,
        isFetching: false,
        isLoading: false,
        isSuccess: false,
      });

      const { readAuthority, unmount } = renderAuthz();

      expect(readAuthority()).toMatchObject({
        decisionKind: "unknown",
        errorKind: expectedKind,
        status: "error",
        userId: null,
      });
      unmount();
    }
  });
});
