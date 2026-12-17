import { fireEvent, render, screen, within } from "@testing-library/react";
import { badgeVariants } from "@polisyos/atlas-ui";

const { useMaybeAuthzMock } = vi.hoisted(() => ({
  useMaybeAuthzMock: vi.fn(),
}));

vi.mock("@/app/authz/AuthzProvider", () => ({
  useMaybeAuthz: () => useMaybeAuthzMock(),
}));
vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({
    locale: "en",
    t: (key: string) => key,
  }),
}));

import MyAccess from "./MyAccess";

function appointment(
  subject: string,
  appointmentId: string,
  permission: string,
  status: "verified" | "review_required" | "revoked" = "verified",
  reason = "appointment_verified",
) {
  return {
    appointment_id: appointmentId,
    revision: 4,
    subject,
    issuer: "organization-issuer",
    tenant_id: "tenant-a",
    cell_id: "cell-a",
    document_sha256: "a".repeat(64),
    selected_fragment: "private source text",
    source_id: null,
    effective_at: "2026-01-01T00:00:00Z",
    expires_at: "2026-12-31T23:59:59Z",
    recorded_at: "2026-01-01T00:00:00Z",
    reason,
    verifier: null,
    status,
    actions: [
      {
        permission,
        effect: "allow" as const,
        resource_kind: "source",
        resource_id: subject + "-source",
        status: "allowed" as const,
        reason: "organization_appointment_verified",
      },
    ],
  };
}

function authzFor(
  userId: string,
  permission: string,
  otherUserId: string,
  otherPermission: string,
  ownStatus: "verified" | "review_required" | "revoked" = "verified",
  ownReason = "appointment_verified",
) {
  return {
    decision: { kind: "verified" },
    roles: new Set<string>(),
    sessionGeneration: 9,
    status: "ready",
    user: {
      principal_type: "user",
      user_id: userId,
      tenant_id: "tenant-a",
      cell_id: "cell-a",
      permissions: [permission],
      organization_authority: {
        membership_revision: 3,
        source_revision: 12,
        membership_source: "organization-directory",
        group_ids: ["group-" + userId],
        action_status: {
          [permission]: "organization_appointment_verified",
          [otherPermission]: "organization_appointment_verified",
        },
        appointments: [
          appointment(
            userId,
            "appointment-" + userId,
            permission,
            ownStatus,
            ownReason,
          ),
          appointment(
            otherUserId,
            "appointment-" + otherUserId,
            otherPermission,
          ),
          {
            ...appointment(
              userId,
              "appointment-cross-tenant-" + userId,
              "organization.cross_tenant.read",
            ),
            tenant_id: "tenant-b",
          },
          {
            ...appointment(
              userId,
              "appointment-cross-cell-" + userId,
              "organization.cross_cell.read",
            ),
            cell_id: "cell-b",
          },
        ],
      },
    },
  };
}

function openDisclosure() {
  fireEvent.click(
    screen.getByRole("button", {
      name: "shell.header.myAccess.trigger",
    }),
  );
  return screen.getByRole("dialog", {
    name: "shell.header.myAccess.title",
  });
}

describe("MyAccess", () => {
  beforeEach(() => {
    useMaybeAuthzMock.mockReset();
  });

  it("shows only the signed-in user's appointments and actions", () => {
    useMaybeAuthzMock.mockReturnValue(
      authzFor(
        "alice",
        "organization.sources.read",
        "bob",
        "organization.documents.publish",
      ),
    );

    const first = render(<MyAccess />);
    let disclosure = openDisclosure();

    expect(
      within(disclosure).getByText("organization.sources.read"),
    ).toBeVisible();
    expect(within(disclosure).getByText("appointment-alice")).toBeVisible();
    expect(within(disclosure).getByText("alice")).toBeVisible();
    expect(
      within(disclosure).queryByText("organization.documents.publish"),
    ).not.toBeInTheDocument();
    expect(
      within(disclosure).queryByText("appointment-bob"),
    ).not.toBeInTheDocument();
    expect(within(disclosure).getByText("group-alice")).toBeVisible();
    expect(
      within(disclosure).queryByText("appointment-cross-tenant-alice"),
    ).not.toBeInTheDocument();
    expect(
      within(disclosure).queryByText("appointment-cross-cell-alice"),
    ).not.toBeInTheDocument();
    expect(
      within(disclosure).queryByText("private source text"),
    ).not.toBeInTheDocument();
    first.unmount();

    useMaybeAuthzMock.mockReturnValue(
      authzFor(
        "bob",
        "organization.documents.publish",
        "alice",
        "organization.sources.read",
      ),
    );
    render(<MyAccess />);
    disclosure = openDisclosure();

    expect(
      within(disclosure).getByText("organization.documents.publish"),
    ).toBeVisible();
    expect(within(disclosure).getByText("appointment-bob")).toBeVisible();
    expect(
      within(disclosure).queryByText("organization.sources.read"),
    ).not.toBeInTheDocument();
    expect(
      within(disclosure).queryByText("appointment-alice"),
    ).not.toBeInTheDocument();
    expect(within(disclosure).getByText("group-bob")).toBeVisible();
    expect(
      within(disclosure).queryByText("appointment-cross-tenant-bob"),
    ).not.toBeInTheDocument();
    expect(
      within(disclosure).queryByText("appointment-cross-cell-bob"),
    ).not.toBeInTheDocument();
    expect(
      within(disclosure).queryByText("private source text"),
    ).not.toBeInTheDocument();
  });

  it.each([
    ["contested", "organization_appointment_conflict", "conflict"],
    ["review_required", "organization_appointment_review_required", "review"],
  ] as const)(
    "shows the current %s decision even for a deny order",
    (status, reason, reasonLabel) => {
      const identity = authzFor("alice", "runs.reissue", "bob", "runs.launch");
      const order = identity.user.organization_authority.appointments[0]!;
      useMaybeAuthzMock.mockReturnValue({
        ...identity,
        user: {
          ...identity.user,
          organization_authority: {
            ...identity.user.organization_authority,
            appointments: [
              {
                ...order,
                actions: [
                  { ...order.actions[0], effect: "deny", status, reason },
                ],
              },
            ],
          },
        },
      });
      render(<MyAccess />);
      const dialog = within(openDisclosure());
      expect(
        dialog.getByText("shell.header.myAccess.actionStatus." + status),
      ).toBeVisible();
      expect(
        dialog.getByText("shell.header.myAccess.reasonText." + reasonLabel),
      ).toBeVisible();
      expect(
        dialog.getByText("shell.header.myAccess.effectValue.deny"),
      ).toBeVisible();
      expect(
        dialog.queryByText("shell.header.myAccess.actionStatus.denied"),
      ).not.toBeInTheDocument();
    },
  );

  it("keeps an allowed row neutral without the current permission", () => {
    const identity = authzFor(
      "alice",
      "organization.sources.read",
      "bob",
      "organization.documents.publish",
    );
    useMaybeAuthzMock.mockReturnValue({
      ...identity,
      user: { ...identity.user, permissions: [] },
    });
    render(<MyAccess />);
    const dialog = within(openDisclosure());
    const badge = dialog.getByTestId("my-access-action-status");
    expect(badge).toHaveTextContent(
      "shell.header.myAccess.actionStatus.not_established",
    );
    expect(badge).toHaveClass(...badgeVariants({ kind: "neutral" }).split(" "));
    expect(
      dialog.queryByText("shell.header.myAccess.actionStatus.available"),
    ).toBeNull();
  });

  it("removes an available action when its unchanged appointment is revoked", () => {
    useMaybeAuthzMock.mockReturnValue(
      authzFor(
        "alice",
        "organization.sources.read",
        "bob",
        "organization.documents.publish",
      ),
    );
    const view = render(<MyAccess />);
    let disclosure = openDisclosure();

    expect(
      within(disclosure).getByText(
        "shell.header.myAccess.actionStatus.available",
      ),
    ).toBeVisible();

    useMaybeAuthzMock.mockReturnValue(
      authzFor(
        "alice",
        "organization.sources.read",
        "bob",
        "organization.documents.publish",
        "revoked",
        "organization_appointment_revoked",
      ),
    );
    view.rerender(<MyAccess />);
    disclosure = screen.getByRole("dialog", {
      name: "shell.header.myAccess.title",
    });

    expect(
      within(disclosure).queryByText(
        "shell.header.myAccess.actionStatus.available",
      ),
    ).not.toBeInTheDocument();
    expect(
      within(disclosure).getByText(
        "shell.header.myAccess.appointmentStatus.revoked",
      ),
    ).toBeVisible();
    expect(
      within(disclosure).getByText("shell.header.myAccess.reasonText.revoked"),
    ).toBeVisible();
    expect(
      within(disclosure).getByText(
        "shell.header.myAccess.actionStatus.revoked",
      ),
    ).toBeVisible();
  });

  it("shows server-reported expiry and review without deriving it locally", () => {
    useMaybeAuthzMock.mockReturnValue(
      authzFor(
        "alice",
        "organization.sources.read",
        "bob",
        "organization.documents.publish",
        "review_required",
        "organization_appointment_expired",
      ),
    );
    render(<MyAccess />);
    const disclosure = openDisclosure();

    expect(
      within(disclosure).getByText(
        "shell.header.myAccess.appointmentStatus.review_required",
      ),
    ).toBeVisible();
    expect(
      within(disclosure).getByText("shell.header.myAccess.reasonText.expired"),
    ).toBeVisible();
    expect(
      within(disclosure).queryByText(
        "shell.header.myAccess.actionStatus.available",
      ),
    ).not.toBeInTheDocument();
    expect(
      within(disclosure).getByText(
        "shell.header.myAccess.actionStatus.review_required",
      ),
    ).toBeVisible();
  });
});
