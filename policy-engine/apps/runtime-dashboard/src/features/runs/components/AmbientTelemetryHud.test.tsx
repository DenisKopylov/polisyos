import { render, screen } from "@testing-library/react";

import type { RunInspectorSummary } from "@/features/runs/context/RunInspectorContext";
import type { PublicDecisionPacket } from "@/features/runs/domain/publicationPacket";
import { LocaleProvider } from "@/shared/i18n/LocaleProvider";

const mocks = vi.hoisted(() => ({
  temporalCursor: vi.fn(),
}));

vi.mock("@/app/authz/AuthzProvider", () => ({
  useMaybeAuthz: () => null,
}));

vi.mock("@/app/providers/FeatureFlagProvider", () => ({
  useFeatureFlags: () => ({
    flags: {},
    source: "env",
    status: { label: "ready" },
  }),
}));

vi.mock("@/shared/ui/temporal/TemporalRuntimeBridge", () => ({
  useMaybeTemporalCursor: () => mocks.temporalCursor(),
}));

vi.mock("@/features/runs/domain/operatorCraft", () => ({
  completeReadingOnboardingStep: vi.fn(),
  OPERATOR_CRAFT_CHANGED_EVENT: "polisyos:test-operator-craft-changed",
  readReviewerThresholdProfile: () => ({
    auditEvent: null,
    threshold: 0.6,
  }),
  setReviewerThreshold: vi.fn(),
}));

import { AmbientTelemetryHud } from "./AmbientTelemetryHud";

function renderHud() {
  render(
    <LocaleProvider>
      <AmbientTelemetryHud
        activeTab="Overview"
        packet={{} as PublicDecisionPacket}
        runId="run-1"
        summary={
          {
            liveTransport: true,
            transportStatus: "connected",
          } as RunInspectorSummary
        }
      />
    </LocaleProvider>,
  );
}

describe("AmbientTelemetryHud temporal scope", () => {
  beforeEach(() => {
    mocks.temporalCursor.mockReturnValue(null);
  });

  it.each([
    ["missing scope", null],
    ["missing valid time", { effectiveScope: {} }],
    [
      "offset-free local time",
      { effectiveScope: { validAt: "2026-12-30T10:00:00" } },
    ],
  ])("keeps %s distinct from the current time", (_label, cursor) => {
    mocks.temporalCursor.mockReturnValue(cursor);

    renderHud();

    const value = screen.getByTestId("ambient-telemetry-valid-at");
    expect(value).toHaveTextContent("not established");
    expect(value).not.toHaveTextContent("now");
  });

  it("renders an explicit valid time with an explicit UTC zone", () => {
    const validAt = "2026-12-30T14:35:12+05:30";
    mocks.temporalCursor.mockReturnValue({ effectiveScope: { validAt } });

    renderHud();

    const value = screen.getByTestId("ambient-telemetry-valid-at");
    expect(
      screen.getByTestId("ambient-telemetry-valid-at-time"),
    ).toHaveAttribute("datetime", validAt);
    expect(value).toHaveTextContent("UTC");
    expect(value).not.toHaveTextContent("now");
  });
});
