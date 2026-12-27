import { render, screen } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { createAppRenderHarness } from "@/test/render";
import GovernanceTab from "./GovernanceTab";

const {
  collaborationEnabledMock,
  collaborationSurfaceMock,
  coreRunIdMock,
  governanceDebugMock,
  publicSectorReadinessMock,
  runBootstrapPendingMock,
} = vi.hoisted(() => ({
  collaborationEnabledMock: vi.fn(),
  collaborationSurfaceMock: vi.fn(),
  coreRunIdMock: vi.fn(),
  governanceDebugMock: vi.fn(),
  publicSectorReadinessMock: vi.fn(),
  runBootstrapPendingMock: vi.fn(),
}));

vi.mock("@/api/hooks/useGovernanceDebug", () => ({
  useSuspenseGovernanceDebug: (runId: string) => governanceDebugMock(runId),
}));

vi.mock("@/features/runs/context/RunInspectorContext", () => ({
  useRunInspector: () => ({
    coreRunId: coreRunIdMock(),
    runBootstrapPending: runBootstrapPendingMock(),
  }),
}));

vi.mock("@/app/authz/AuthzProvider", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/app/authz/AuthzProvider")>();
  return {
    ...actual,
    useReviewCollaborationEnabled: () => collaborationEnabledMock(),
  };
});

vi.mock("@/app/realtime/useReviewCollaborationSurface", () => ({
  useReviewCollaborationSurface: (options: unknown) => {
    collaborationSurfaceMock(options);
    return {
      connectionError: false,
      cursors: [],
      isLockedByAnother: false,
      lock: null,
      participants: null,
      status: "disconnected",
    };
  },
}));

vi.mock("@/features/runs/components/DisputeRegistryPanel", () => ({
  DisputeRegistryPanel: () => null,
}));

vi.mock("@/features/runs/components/PublicSectorReadinessPanel", () => ({
  PublicSectorReadinessPanel: ({ runId }: { runId: string }) => {
    publicSectorReadinessMock(runId);
    return null;
  },
}));

vi.mock("@/features/runs/components/GovernanceReport", () => ({
  default: () => <div data-testid="governance-report" />,
}));

function renderGovernanceTab(search: string) {
  const { baseWrapper: BaseProviders } = createAppRenderHarness();
  const router = createMemoryRouter(
    [
      {
        path: "/runs/:runId/governance",
        element: (
          <BaseProviders>
            <GovernanceTab />
          </BaseProviders>
        ),
      },
    ],
    { initialEntries: [`/runs/run-1/governance${search}`] },
  );
  return render(<RouterProvider router={router} />);
}

function expectCollaborationEnabled(resourceBinding?: {
  audience: string;
  grantId: string;
  resourceId: string;
}) {
  expect(collaborationSurfaceMock).toHaveBeenLastCalledWith(
    expect.objectContaining({
      enabled: true,
      resourceBinding,
      reviewId: "run:run-1:governance",
    }),
  );
}

describe("GovernanceTab review resource selection", () => {
  beforeEach(() => {
    collaborationEnabledMock.mockReset().mockReturnValue(true);
    collaborationSurfaceMock.mockReset();
    coreRunIdMock.mockReset().mockReturnValue("run-1");
    governanceDebugMock.mockReset().mockImplementation((runId: string) => ({
      data: {
        debug: {
          fallback_from_decision_packet: false,
          issues: [],
          notes: [],
          run_id: runId,
          source_kind: "core_run",
        },
      },
    }));
    publicSectorReadinessMock.mockReset();
    runBootstrapPendingMock.mockReset().mockReturnValue(false);
  });

  it("keeps an ordinary unbound review room when no selector is present", async () => {
    renderGovernanceTab("");

    expect(await screen.findByTestId("governance-report")).toBeVisible();
    expectCollaborationEnabled(undefined);
    expect(governanceDebugMock).toHaveBeenCalledWith("run-1");
    expect(publicSectorReadinessMock).toHaveBeenCalledWith("run-1");
  });

  it("passes the exact complete opaque selection to collaboration only", async () => {
    renderGovernanceTab(
      "?review_grant_id=opaque-grant%3Aref&resource_id=urn%3Apolicyos%3Aartifact%3Aone&audience=reviewer",
    );

    expect(await screen.findByTestId("governance-report")).toBeVisible();
    expectCollaborationEnabled({
      audience: "reviewer",
      grantId: "opaque-grant:ref",
      resourceId: "urn:policyos:artifact:one",
    });
    expect(governanceDebugMock).toHaveBeenCalledWith("run-1");
    expect(
      screen.queryByText(/opaque-grant|urn:policyos|reviewer/u),
    ).toBeNull();
  });

  it.each([
    ["partial", "?review_grant_id=grant-only"],
    [
      "duplicated",
      "?review_grant_id=grant-one&review_grant_id=grant-two&resource_id=urn%3Aone&audience=reviewer",
    ],
    ["empty", "?review_grant_id=&resource_id=urn%3Aone&audience=reviewer"],
    ["wrong grant key", "?grant_id=grant-one"],
    ...["grant_id", "grantId", "reviewGrantId", "resourceId"].map(
      (alias): [string, string] => [
        `mixed canonical and ${alias}`,
        `?review_grant_id=grant-one&resource_id=urn%3Aone&audience=reviewer&${alias}=grant-two`,
      ],
    ),
  ])("disables only collaboration for %s selectors", async (_label, search) => {
    renderGovernanceTab(search);

    expect(await screen.findByTestId("governance-report")).toBeVisible();
    expect(collaborationSurfaceMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        enabled: false,
        resourceBinding: undefined,
      }),
    );
    expect(governanceDebugMock).toHaveBeenCalledWith("run-1");
    expect(screen.queryByText(/grant-one|grant-two|urn:one/u)).toBeNull();
  });

  it("uses the confirmed Core ID for producer reads while keeping the route ID for collaboration", async () => {
    coreRunIdMock.mockReturnValue("core-run-2");

    renderGovernanceTab("");

    expect(await screen.findByTestId("governance-report")).toBeVisible();
    expect(governanceDebugMock).toHaveBeenCalledWith("core-run-2");
    expect(publicSectorReadinessMock).toHaveBeenCalledWith("core-run-2");
    expectCollaborationEnabled(undefined);
    expect(collaborationSurfaceMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        reviewId: "run:run-1:governance",
        runId: "run-1",
      }),
    );
  });

  it("does not fall back to the route ID when no confirmed Core ID is available", () => {
    coreRunIdMock.mockReturnValue(null);

    renderGovernanceTab("");

    expect(screen.getByRole("status")).toHaveTextContent("Unavailable");
    expect(governanceDebugMock).not.toHaveBeenCalled();
    expect(publicSectorReadinessMock).not.toHaveBeenCalled();
    expect(collaborationSurfaceMock).not.toHaveBeenCalled();
  });
});
