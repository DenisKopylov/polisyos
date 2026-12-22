import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

const {
  useCapabilitySearchMock,
  useRunsSampleMock,
  useMaybeAuthzMock,
  useFeatureFlagsMock,
  useInterfaceModeMock,
} = vi.hoisted(() => ({
  useCapabilitySearchMock: vi.fn(() => ({ data: undefined })),
  useRunsSampleMock: vi.fn(),
  useMaybeAuthzMock: vi.fn(),
  useFeatureFlagsMock: vi.fn(),
  useInterfaceModeMock: vi.fn(),
}));

vi.mock("@/features/runs", () => ({
  useRunsSample: () => useRunsSampleMock(),
}));
vi.mock("@/api/hooks/useCapabilitySearch", () => ({
  createCapabilitySearchRequest: () => ({}),
  useCapabilitySearch: useCapabilitySearchMock,
}));
vi.mock("@/api/hooks/useHealth", () => ({
  useHealth: () => ({
    data: { status: "ok" },
    isError: false,
    isLoading: false,
  }),
}));
vi.mock("@/app/authz/AuthzProvider", () => ({
  useAuthzDecision: () => ({
    isWorkspaceAllowed: () => true,
    kind: "verified",
  }),
  useMaybeAuthz: () => useMaybeAuthzMock(),
}));
vi.mock("@/app/providers/FeatureFlagProvider", () => ({
  useFeatureFlags: () => useFeatureFlagsMock(),
}));
vi.mock("@/app/providers/InterfaceModeProvider", () => ({
  useInterfaceMode: () => useInterfaceModeMock(),
}));
vi.mock("@/app/providers/ThemeProvider", () => ({
  useTheme: () => ({ theme: "light", toggleTheme: vi.fn() }),
}));
vi.mock("@/app/providers/RunsLiveProvider", () => ({
  useRunsLiveStatus: () => ({ lastEventAt: null, status: "offline" }),
}));
vi.mock("@/app/workspaces", () => ({
  getWorkspaceNavigationWithOptions: () => [],
  resolveWorkspaceKey: () => "runsDecisions",
  WORKSPACES: {
    runsDecisions: {
      resolveHeader: () => ({
        eyebrowKey: "eyebrow",
        subtitleKey: "subtitle",
        titleKey: "title",
      }),
    },
  },
}));
vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({
    locale: "en",
    setLocale: vi.fn(),
    t: (key: string) => key,
  }),
  useOptionalI18n: () => ({ t: (key: string) => key }),
}));
vi.mock("@/shared/ui/trust-view", () => ({
  TrustViewToggle: () => null,
}));

import {
  EpochSemanticsProvider,
  type EpochSemantics,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import Header from "./Header";

beforeEach(() => {
  useMaybeAuthzMock.mockReturnValue({
    decision: { kind: "unknown" },
    roles: new Set<string>(),
    sessionGeneration: null,
    status: "loading",
    user: undefined,
  });
  useFeatureFlagsMock.mockReturnValue({ flags: { enableAtlasV2: false } });
  useInterfaceModeMock.mockReturnValue({ isClerk: false, mode: "analyst" });
});

function renderHeader() {
  return render(
    <MemoryRouter initialEntries={["/runs"]}>
      <Header />
    </MemoryRouter>,
  );
}

function renderHeaderWithParentEpoch(epoch: EpochSemantics) {
  return render(
    <MemoryRouter initialEntries={["/runs"]}>
      <EpochSemanticsProvider value={epoch}>
        <Header />
      </EpochSemanticsProvider>
    </MemoryRouter>,
  );
}

function expectReviewEpochNonreceipt() {
  const readout = screen.getByTestId("header-review-required-readout");
  const limitation = within(readout).getByTestId(
    "header-review-epoch-limitation",
  );
  expect(
    within(limitation).getByText("epochChrome.notEstablished", {
      selector: "summary",
    }),
  ).toBeInTheDocument();
  expect(
    within(limitation).getByTestId("time-semantics-epoch-status"),
  ).toHaveTextContent("epochChrome.status.not_established");
}

describe("Header", () => {
  it("uses separate analyst and case-preparation workspace labels", () => {
    useRunsSampleMock.mockReturnValue({ data: undefined });
    useFeatureFlagsMock.mockReturnValue({
      flags: { enableAtlasV2: true },
    });
    useInterfaceModeMock.mockReturnValue({
      isClerk: false,
      mode: "analyst",
    });

    const view = renderHeader();
    expect(screen.getByText("shell.header.analystShell")).toBeVisible();
    expect(useCapabilitySearchMock).toHaveBeenLastCalledWith(
      {},
      undefined,
      true,
    );

    useInterfaceModeMock.mockReturnValue({
      isClerk: true,
      mode: "clerk",
    });
    view.rerender(
      <MemoryRouter initialEntries={["/runs"]}>
        <Header />
      </MemoryRouter>,
    );

    expect(screen.getByText("shell.header.shellLite")).toBeVisible();
    expect(useCapabilitySearchMock).toHaveBeenLastCalledWith(
      {},
      undefined,
      false,
    );
    expect(
      screen.queryByText("shell.header.analystShell"),
    ).not.toBeInTheDocument();
  });

  it("shows only roles from the currently verified user identity", () => {
    useRunsSampleMock.mockReturnValue({ data: undefined });
    useMaybeAuthzMock.mockReturnValue({
      decision: { kind: "verified" },
      roles: new Set(["policy_analyst", "reviewer"]),
      sessionGeneration: 17,
      status: "ready",
      user: {
        principal_type: "user",
        tenant_id: "tenant-a",
        user_id: "analyst-a",
      },
    });

    renderHeader();

    expect(screen.getByTestId("header-verified-roles")).toHaveAttribute(
      "data-role-state",
      "verified",
    );
    expect(screen.getByTestId("header-verified-roles")).toHaveTextContent(
      "policy_analyst, reviewer",
    );
    expect(
      screen.getByRole("button", {
        name: "shell.header.myAccess.trigger",
      }),
    ).toBeVisible();
  });

  it("distinguishes a verified empty role set from an unverified identity", () => {
    useRunsSampleMock.mockReturnValue({ data: undefined });
    useMaybeAuthzMock.mockReturnValue({
      decision: { kind: "verified" },
      roles: new Set<string>(),
      sessionGeneration: 17,
      status: "ready",
      user: {
        principal_type: "user",
        tenant_id: "tenant-a",
        user_id: "analyst-a",
      },
    });
    const view = renderHeader();
    expect(screen.getByTestId("header-verified-roles")).toHaveAttribute(
      "data-role-state",
      "not_reported",
    );
    expect(screen.getByText("shell.header.roleNotReported")).toBeVisible();

    useMaybeAuthzMock.mockReturnValue({
      decision: { kind: "unknown" },
      roles: new Set<string>(),
      sessionGeneration: null,
      status: "unverified",
      user: undefined,
    });
    view.rerender(
      <MemoryRouter initialEntries={["/runs"]}>
        <Header />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("header-verified-roles")).toHaveAttribute(
      "data-role-state",
      "unverified",
    );
    expect(screen.getByText("shell.header.roleUnverified")).toBeVisible();
    expect(
      screen.queryByRole("button", {
        name: "shell.header.myAccess.trigger",
      }),
    ).not.toBeInTheDocument();
  });

  it("does not present a stable review queue when owner facts are absent", () => {
    useRunsSampleMock.mockReturnValue({ data: undefined });

    renderHeader();

    const review = screen.getByText("shell.header.reviewSampleUnknown", {
      selector: '[data-authority-source="review_required_aggregate"]',
    });
    expect(review).toHaveAttribute(
      "data-authority-recognition",
      "unrecognized",
    );
    expect(review).toHaveTextContent("shell.header.reviewSampleUnknown");
    expect(
      screen.queryByText("shell.header.queueStable"),
    ).not.toBeInTheDocument();
    expectReviewEpochNonreceipt();
  });

  it("derives review-required and sample-clear labels only from complete owner facts", () => {
    const completePage = {
      count: 1,
      total: 1,
      next_cursor: null,
    };
    useRunsSampleMock.mockReturnValue({
      data: {
        runs: [{ decision_review_required: true }],
        page: completePage,
      },
    });
    const view = renderHeader();
    let review = screen.getByText("shell.header.runsInReview", {
      selector: '[data-authority-source="review_required_aggregate"]',
    });
    expect(review).toHaveAttribute("data-presentation-tone", "warn");
    expect(review).toHaveTextContent("shell.header.runsInReview");
    expectReviewEpochNonreceipt();

    useRunsSampleMock.mockReturnValue({
      data: {
        runs: [{ decision_review_required: false }],
        page: completePage,
      },
    });
    view.rerender(
      <MemoryRouter initialEntries={["/runs"]}>
        <Header />
      </MemoryRouter>,
    );
    review = screen.getByText("shell.header.noRunsRequireReviewInSample", {
      selector: '[data-authority-source="review_required_aggregate"]',
    });
    expect(review).toHaveAttribute("data-presentation-tone", "ok");
    expect(review).toHaveTextContent(
      "shell.header.noRunsRequireReviewInSample",
    );
    expectReviewEpochNonreceipt();
  });

  it("keeps unrecognized owner values out of both current review totals", () => {
    useRunsSampleMock.mockReturnValue({
      data: {
        runs: [{ decision_review_required: "false" }],
        page: { count: 1, total: 1, next_cursor: null },
      },
    });

    renderHeader();

    expect(
      screen.getByText("shell.header.reviewSampleUnknown", {
        selector: '[data-authority-source="review_required_aggregate"]',
      }),
    ).toHaveAttribute("data-authority-recognition", "unrecognized");
    expect(
      screen.queryByText("shell.header.runsInReview"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("shell.header.noRunsRequireReviewInSample"),
    ).not.toBeInTheDocument();
    expectReviewEpochNonreceipt();
  });

  it("keeps a partial sample unknown but preserves an observed positive review", () => {
    const runs = Array.from({ length: 24 }, (_, index) => ({
      decision_review_required: false,
      run_id: `run-${index + 1}`,
    }));
    useRunsSampleMock.mockReturnValue({
      data: {
        runs,
        page: {
          count: 24,
          total: 25,
          next_cursor: "more",
        },
      },
    });

    const view = renderHeader();
    let review = screen.getByText("shell.header.reviewSampleUnknown", {
      selector: '[data-authority-source="review_required_aggregate"]',
    });
    expect(review).toHaveAttribute(
      "data-authority-recognition",
      "unrecognized",
    );
    expect(review).not.toHaveAttribute("data-presentation-tone", "ok");
    expect(
      screen.queryByText("shell.header.queueStable"),
    ).not.toBeInTheDocument();
    expectReviewEpochNonreceipt();

    useRunsSampleMock.mockReturnValue({
      data: {
        runs: [
          { ...runs[0], decision_review_required: true },
          ...runs.slice(1),
        ],
        page: {
          count: 24,
          total: 25,
          next_cursor: "more",
        },
      },
    });
    view.rerender(
      <MemoryRouter initialEntries={["/runs"]}>
        <Header />
      </MemoryRouter>,
    );
    review = screen.getByText("shell.header.runsInReviewSample", {
      selector: '[data-authority-source="review_required_aggregate"]',
    });
    expect(review).toHaveAttribute("data-authority-recognition", "recognized");
    expect(review).toHaveAttribute("data-presentation-tone", "warn");
    expectReviewEpochNonreceipt();
  });

  it("keeps the review sample epoch unestablished under an unrelated current parent", () => {
    const epochRef = `sha256:${"a".repeat(64)}`;
    useRunsSampleMock.mockReturnValue({
      data: {
        runs: [{ decision_review_required: true }],
        page: { count: 1, total: 1, next_cursor: null },
      },
    });

    renderHeaderWithParentEpoch({
      asOf: "2026-12-01T12:00:00Z",
      asOfReason: null,
      currentEpochRef: epochRef,
      epochRefs: [epochRef],
      kind: "admitted",
      projectionSemanticHash: `sha256:${"b".repeat(64)}`,
      revalidationRequired: false,
      status: "current",
      validityStatus: "active",
    });

    expect(
      screen.getByText("shell.header.runsInReview", {
        selector: '[data-authority-source="review_required_aggregate"]',
      }),
    ).toHaveAttribute("data-presentation-tone", "warn");
    expectReviewEpochNonreceipt();
  });
});
