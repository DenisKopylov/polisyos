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

type OrganizationAuthzFixtureOptions = {
  userId?: string;
  tenantId?: string;
  cellId?: string;
  appointmentSubject?: string;
  appointmentTenantId?: string;
  appointmentCellId?: string;
  appointmentStatus?: "verified" | "review_required" | "revoked";
  permissionStatus?: string | null;
  permission?: string;
  actionPermission?: string;
  actionStatus?:
    | "allowed"
    | "denied"
    | "review_required"
    | "contested"
    | "revoked";
  effect?: "allow" | "deny";
  resourceKind?: string | null;
  resourceId?: string | null;
  groupIds?: string[];
  expiresAt?: string;
};

function organizationPrincipal(options: OrganizationAuthzFixtureOptions = {}) {
  const userId = options.userId ?? "analyst-a";
  const tenantId = options.tenantId ?? "tenant-a";
  const cellId = options.cellId ?? "cell-a";
  const permission = options.permission ?? "runs.launch";
  const permissionStatus =
    options.permissionStatus === undefined
      ? "organization_appointment_verified"
      : options.permissionStatus;

  return {
    ...authenticatedPrincipal,
    user_id: userId,
    display_name: userId,
    tenant_id: tenantId,
    cell_id: cellId,
    permissions: ["dashboard.view", permission],
    organization_authority: {
      membership_revision: 2,
      source_revision: 3,
      membership_source: "https://identity.example.test",
      group_ids: options.groupIds ?? ["group/reviewers"],
      action_status:
        permissionStatus === null ? {} : { [permission]: permissionStatus },
      appointments: [
        {
          appointment_id: "appointment-a",
          revision: 1,
          subject: options.appointmentSubject ?? userId,
          issuer: "policy-board",
          tenant_id: options.appointmentTenantId ?? tenantId,
          cell_id: options.appointmentCellId ?? cellId,
          document_sha256: "a".repeat(64),
          source_id: "appointment-document",
          effective_at: "2026-01-01T00:00:00Z",
          expires_at: options.expiresAt ?? "2099-01-01T00:00:00Z",
          recorded_at: "2026-01-01T00:00:00Z",
          reason: "Current role appointment",
          verifier: "independent-reviewer",
          status: options.appointmentStatus ?? "verified",
          actions: [
            {
              permission: options.actionPermission ?? permission,
              effect: options.effect ?? "allow",
              resource_kind:
                options.resourceKind === undefined
                  ? "control_job"
                  : options.resourceKind,
              resource_id:
                options.resourceId === undefined
                  ? "urn:polisyos:control-job:current"
                  : options.resourceId,
              status: options.actionStatus ?? "allowed",
              reason: "organization_appointment_verified",
            },
          ],
        },
      ],
    },
  };
}

function AuthorityProbe() {
  const authz = useAuthz();
  const decision = useAuthzDecision();
  const collaborationEnabled = useReviewCollaborationEnabled();

  return (
    <output>
      {JSON.stringify({
        canLaunch: authz.can("runs.launch"),
        canReview: authz.can("runs.review"),
        canDashboard: authz.can("dashboard.view"),
        permissions: [...authz.permissions].sort(),
        organizationGroups: authz.user?.organization_authority?.group_ids ?? [],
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
    rerender: () =>
      view.rerender(
        <AuthzProvider>
          <AuthorityProbe />
        </AuthzProvider>,
      ),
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

  it("gates governed commands on the exact current self appointment", () => {
    const current = organizationPrincipal();
    useAuthMeMock.mockReturnValue({
      data: current,
      isError: false,
      isLoading: false,
      isFetching: false,
      isSuccess: true,
    });

    const view = renderAuthz();
    expect(view.readAuthority()).toMatchObject({
      canLaunch: true,
      canDashboard: true,
      permissions: ["dashboard.view", "runs.launch"],
      organizationGroups: ["group/reviewers"],
      workspaceAllowed: true,
      decisionCanLaunch: true,
      userId: "analyst-a",
    });

    // Keep the permission list and all action markers intact; only the signed
    // appointment state changes. The revoked status must remove the command.
    const revoked = organizationPrincipal({ appointmentStatus: "revoked" });
    expect(revoked.permissions).toEqual(current.permissions);
    expect(revoked.organization_authority.action_status).toEqual(
      current.organization_authority.action_status,
    );
    expect(revoked.organization_authority.appointments[0].actions).toEqual(
      current.organization_authority.appointments[0].actions,
    );
    useAuthMeMock.mockReturnValue({
      data: revoked,
      isError: false,
      isLoading: false,
      isFetching: false,
      isSuccess: true,
    });
    view.rerender();
    expect(view.readAuthority()).toMatchObject({
      canLaunch: false,
      canDashboard: true,
      permissions: ["dashboard.view"],
      organizationGroups: ["group/reviewers"],
      workspaceAllowed: false,
      decisionCanLaunch: false,
      userId: "analyst-a",
    });

    const otherEmployee = organizationPrincipal({
      userId: "analyst-b",
      tenantId: "tenant-b",
      cellId: "cell-b",
      appointmentSubject: "analyst-a",
      appointmentTenantId: "tenant-a",
      appointmentCellId: "cell-a",
      groupIds: ["group/readers"],
    });
    useAuthMeMock.mockReturnValue({
      data: otherEmployee,
      isError: false,
      isLoading: false,
      isFetching: false,
      isSuccess: true,
    });
    view.rerender();
    expect(view.readAuthority()).toMatchObject({
      canLaunch: false,
      canDashboard: true,
      permissions: ["dashboard.view"],
      organizationGroups: ["group/readers"],
      workspaceAllowed: false,
      userId: "analyst-b",
    });
    view.unmount();
  });

  it("withdraws governed review collaboration when its appointment is revoked", () => {
    const current = organizationPrincipal({ permission: "runs.review" });
    useAuthMeMock.mockReturnValue({
      data: current,
      isError: false,
      isLoading: false,
      isFetching: false,
      isSuccess: true,
    });

    const view = renderAuthz();
    expect(view.readAuthority()).toMatchObject({
      canReview: true,
      collaborationEnabled: true,
      permissions: ["dashboard.view", "runs.review"],
    });

    const revoked = {
      ...current,
      organization_authority: {
        ...current.organization_authority,
        appointments: current.organization_authority.appointments.map(
          (appointment) => ({ ...appointment, status: "revoked" as const }),
        ),
      },
    };
    expect(revoked.permissions).toEqual(current.permissions);
    expect(revoked.feature_overrides).toEqual(current.feature_overrides);
    expect(revoked.organization_authority.action_status).toEqual(
      current.organization_authority.action_status,
    );
    expect(revoked.organization_authority.appointments[0].actions).toEqual(
      current.organization_authority.appointments[0].actions,
    );
    useAuthMeMock.mockReturnValue({
      data: revoked,
      isError: false,
      isLoading: false,
      isFetching: false,
      isSuccess: true,
    });
    view.rerender();
    expect(view.readAuthority()).toMatchObject({
      canReview: false,
      collaborationEnabled: false,
      permissions: ["dashboard.view"],
    });
    view.unmount();
  });

  it("fails closed on expired, conflicted, incomplete, or inexact action evidence", () => {
    const refused = [
      {
        label: "expired appointment requiring review",
        identity: organizationPrincipal({
          appointmentStatus: "review_required",
          permissionStatus: "organization_appointment_not_current",
          actionStatus: "review_required",
          expiresAt: "2020-01-01T00:00:00Z",
        }),
      },
      {
        label: "conflicted permission status",
        identity: organizationPrincipal({
          permissionStatus: "organization_appointment_conflict",
          actionStatus: "contested",
        }),
      },
      {
        label: "missing permission status",
        identity: organizationPrincipal({ permissionStatus: null }),
      },
      {
        label: "missing exact resource kind",
        identity: organizationPrincipal({ resourceKind: null }),
      },
      {
        label: "missing exact resource id",
        identity: organizationPrincipal({ resourceId: null }),
      },
      {
        label: "denying action",
        identity: organizationPrincipal({ effect: "deny" }),
      },
      {
        label: "non-allowed action status",
        identity: organizationPrincipal({ actionStatus: "denied" }),
      },
      {
        label: "appointment for another subject",
        identity: organizationPrincipal({ appointmentSubject: "analyst-b" }),
      },
      {
        label: "appointment for another tenant",
        identity: organizationPrincipal({ appointmentTenantId: "tenant-b" }),
      },
      {
        label: "appointment for another cell",
        identity: organizationPrincipal({ appointmentCellId: "cell-b" }),
      },
    ];

    for (const { label, identity } of refused) {
      useAuthMeMock.mockReturnValue({
        data: identity,
        isError: false,
        isLoading: false,
        isFetching: false,
        isSuccess: true,
      });
      const view = renderAuthz();
      expect({ label, authority: view.readAuthority() }).toMatchObject({
        label,
        authority: {
          canLaunch: false,
          canDashboard: true,
          permissions: ["dashboard.view"],
          workspaceAllowed: false,
          decisionCanLaunch: false,
        },
      });
      view.unmount();
    }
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
