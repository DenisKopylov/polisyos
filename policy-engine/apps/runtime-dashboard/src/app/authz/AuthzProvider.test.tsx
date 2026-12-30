import { act, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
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
    generated_at: new Date().toISOString(),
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
  effectiveAt?: string;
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
          effective_at:
            options.effectiveAt ?? new Date(Date.now() - 60_000).toISOString(),
          expires_at:
            options.expiresAt ??
            new Date(Date.now() + 24 * 60 * 60_000).toISOString(),
          recorded_at: new Date(Date.now() - 60_000).toISOString(),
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
  const [liveProbe, setLiveProbe] = useState<{
    canLaunch: boolean;
    canDashboard: boolean;
    workspaceAllowed: boolean;
  } | null>(null);

  return (
    <>
      <output>
        {JSON.stringify({
          canLaunch: authz.can("runs.launch"),
          canReview: authz.can("runs.review"),
          canDashboard: authz.can("dashboard.view"),
          permissions: [...authz.permissions].sort(),
          organizationGroups:
            authz.user?.organization_authority?.group_ids ?? [],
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
      <button
        type="button"
        onClick={() =>
          setLiveProbe({
            canLaunch: authz.can("runs.launch"),
            canDashboard: authz.can("dashboard.view"),
            workspaceAllowed: authz.isWorkspaceAllowed("scenarioComposer"),
          })
        }
      >
        Recheck current authorization
      </button>
      <span data-testid="live-probe">
        {liveProbe ? JSON.stringify(liveProbe) : ""}
      </span>
    </>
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
    readLiveProbe: () =>
      JSON.parse(screen.getByTestId("live-probe").textContent ?? "null"),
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
    vi.useRealTimers();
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

  it("starts a verified appointment at its effective instant", () => {
    vi.useFakeTimers();
    const now = new Date("2026-06-01T12:00:00.000Z");
    vi.setSystemTime(now);
    useAuthMeMock.mockReturnValue({
      data: organizationPrincipal({
        effectiveAt: new Date(now.getTime() + 5_000).toISOString(),
        expiresAt: new Date(now.getTime() + 60_000).toISOString(),
      }),
      isError: false,
      isLoading: false,
      isFetching: false,
      isSuccess: true,
    });

    const view = renderAuthz();
    expect(view.readAuthority()).toMatchObject({
      canLaunch: false,
      decisionCanLaunch: false,
    });

    act(() => vi.advanceTimersByTime(4_999));
    expect(view.readAuthority()).toMatchObject({ canLaunch: false });
    act(() => vi.advanceTimersByTime(1));
    expect(view.readAuthority()).toMatchObject({
      canLaunch: true,
      decisionCanLaunch: true,
    });
    view.unmount();
  });

  it("grants only complete clock ticks inside a submillisecond appointment", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-06-01T12:00:00.000Z"));
    useAuthMeMock.mockReturnValue({
      data: organizationPrincipal({
        effectiveAt: "2026-06-01T17:30:00.000001+05:30",
        expiresAt: "2026-06-01T12:00:00.002999Z",
      }),
      isError: false,
      isLoading: false,
      isFetching: false,
      isSuccess: true,
    });
    const view = renderAuthz();
    expect(view.readAuthority()).toMatchObject({
      canLaunch: false,
      decisionCanLaunch: false,
    });
    act(() => vi.advanceTimersByTime(1));
    expect(view.readAuthority()).toMatchObject({
      canLaunch: true,
      decisionCanLaunch: true,
    });
    act(() => vi.advanceTimersByTime(1));
    expect(view.readAuthority()).toMatchObject({
      canLaunch: false,
      decisionCanLaunch: false,
    });
    view.unmount();
  });

  it("withdraws an expired appointment on its boundary and after tab sleep", () => {
    vi.useFakeTimers();
    const now = new Date("2026-06-01T12:00:00.000Z");
    vi.setSystemTime(now);
    useAuthMeMock.mockReturnValue({
      data: organizationPrincipal({
        expiresAt: new Date(now.getTime() + 5_000).toISOString(),
      }),
      isError: false,
      isLoading: false,
      isFetching: false,
      isSuccess: true,
    });

    const view = renderAuthz();
    expect(view.readAuthority()).toMatchObject({ canLaunch: true });
    act(() => vi.advanceTimersByTime(4_999));
    expect(view.readAuthority()).toMatchObject({ canLaunch: true });
    act(() => vi.advanceTimersByTime(1));
    expect(view.readAuthority()).toMatchObject({
      canLaunch: false,
      canDashboard: true,
      decisionCanLaunch: false,
      permissions: ["dashboard.view"],
    });

    const resumed = organizationPrincipal({
      expiresAt: new Date(now.getTime() + 10_000).toISOString(),
    });
    useAuthMeMock.mockReturnValue({
      data: resumed,
      isError: false,
      isLoading: false,
      isFetching: false,
      isSuccess: true,
    });
    view.rerender();
    expect(view.readAuthority()).toMatchObject({ canLaunch: true });

    act(() => vi.setSystemTime(new Date(now.getTime() + 11_000)));
    fireEvent.focus(window);
    expect(view.readAuthority()).toMatchObject({
      canLaunch: false,
      decisionCanLaunch: false,
      permissions: ["dashboard.view"],
    });
    view.unmount();
  });

  it("rechecks a governed permission at invocation when the expiry timer has not run", () => {
    vi.useFakeTimers();
    const now = new Date("2026-06-01T12:00:00.000Z");
    vi.setSystemTime(now);
    useAuthMeMock.mockReturnValue({
      data: organizationPrincipal({
        expiresAt: new Date(now.getTime() + 5_000).toISOString(),
      }),
      isError: false,
      isLoading: false,
      isFetching: false,
      isSuccess: true,
    });

    const view = renderAuthz();
    expect(view.readAuthority()).toMatchObject({
      canLaunch: true,
      canDashboard: true,
      workspaceAllowed: true,
    });

    act(() => vi.setSystemTime(new Date(now.getTime() + 5_000)));
    fireEvent.click(
      screen.getByRole("button", { name: "Recheck current authorization" }),
    );
    expect(view.readLiveProbe()).toEqual({
      canLaunch: false,
      canDashboard: true,
      workspaceAllowed: false,
    });
    view.unmount();
  });

  it("fails closed when authMe first settles after the appointment expired", () => {
    vi.useFakeTimers();
    const now = new Date("2026-06-01T12:00:00.000Z");
    vi.setSystemTime(now);
    useAuthMeMock.mockReturnValue({
      data: undefined,
      isError: false,
      isLoading: true,
      isFetching: true,
      isSuccess: false,
    });
    const view = renderAuthz();

    const expiresAt = new Date(now.getTime() + 5_000);
    act(() => vi.setSystemTime(new Date(now.getTime() + 10_000)));
    useAuthMeMock.mockReturnValue({
      data: organizationPrincipal({ expiresAt: expiresAt.toISOString() }),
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
      workspaceAllowed: false,
      decisionCanLaunch: false,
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
          expiresAt: new Date(Date.now() - 1).toISOString(),
        }),
      },
      {
        label: "invalid expiry date",
        identity: organizationPrincipal({
          expiresAt: "2026-02-30T00:00:00Z",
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
