import { screen, within } from "@testing-library/react";

import { createInteractionState } from "@/shared/lib/domain/statusOwnership";
import { renderWithProviders } from "@/test/render";

import { FreshnessBraidPanel } from "./FreshnessBraidPanel";

describe("FreshnessBraidPanel", () => {
  it("labels diagnostic state explicitly and keeps SLA clothing neutral", () => {
    renderWithProviders(
      <FreshnessBraidPanel
        view={{
          projectionGeneratedAt: "2026-08-21T12:00:00Z",
          governingConnectorHealthLagMs: 28 * 60 * 60 * 1000,
          governingThreadId: "tax-ledger",
          joinNodes: [],
          threads: [
            {
              connectorId: "tax-ledger",
              connectorHealthCheckedAt: "2026-08-20T08:00:00Z",
              connectorHealthLagMs: 28 * 60 * 60 * 1000,
              connectorHealthState: createInteractionState(
                "fail",
                "diagnostic_display",
              ),
              governing: true,
              label: "tax-ledger",
              profileIds: [],
              sourceAsOf: null,
              connectorHealthSlaMs: 24 * 60 * 60 * 1000,
              runAcquisitionItemCount: 1,
              layoutWeight: 1,
            },
            {
              connectorId: "profile-only",
              connectorHealthCheckedAt: null,
              connectorHealthLagMs: null,
              connectorHealthState: createInteractionState(
                "unknown",
                "diagnostic_display",
              ),
              governing: false,
              label: "profile-only",
              profileIds: [],
              sourceAsOf: null,
              connectorHealthSlaMs: 24 * 60 * 60 * 1000,
              runAcquisitionItemCount: null,
              layoutWeight: 1,
            },
            {
              connectorId: "selected-zero",
              connectorHealthCheckedAt: null,
              connectorHealthLagMs: null,
              connectorHealthState: createInteractionState(
                "unknown",
                "diagnostic_display",
              ),
              governing: false,
              label: "selected-zero",
              profileIds: [],
              sourceAsOf: null,
              connectorHealthSlaMs: 24 * 60 * 60 * 1000,
              runAcquisitionItemCount: 0,
              layoutWeight: 1,
            },
          ],
        }}
      />,
    );

    const panel = screen.getByTestId("freshness-braid-panel");
    expect(panel).toHaveAttribute(
      "data-projection-generated-at",
      "2026-08-21T12:00:00Z",
    );
    expect(
      within(panel).getByText(/generated|згенеровано/iu, {
        selector: '[data-time-role="projection_generated_at"]',
      }),
    ).toBeInTheDocument();

    const [thread, profileOnlyThread, selectedZeroThread] =
      screen.getAllByRole("listitem");
    if (!thread || !profileOnlyThread || !selectedZeroThread) {
      throw new Error("expected three connector freshness rows");
    }
    expect(thread).toHaveAttribute(
      "data-interaction-purpose",
      "diagnostic_display",
    );
    expect(thread).toHaveAttribute("data-display-state", "fail");
    expect(thread).toHaveAttribute(
      "data-freshness-basis",
      "connector_health_check",
    );
    const healthCheckTime = within(thread).getByText(/observed|спостереж/iu, {
      selector: '[data-time-role="connector_health_check"]',
    });
    expect(healthCheckTime).toHaveAttribute(
      "data-observed-at",
      "2026-08-20T08:00:00Z",
    );
    expect(
      within(thread).getByText(/unknown|невідомо/iu, {
        selector: '[data-time-role="source_as_of"]',
      }),
    ).toBeInTheDocument();
    expect(thread).not.toHaveClass("border-warning/50", "bg-warning/5");
    expect(within(thread).getByText("fail")).toHaveClass("text-muted");
    expect(profileOnlyThread).toHaveAttribute("data-display-state", "unknown");
    expect(
      within(profileOnlyThread).getByText(/unknown|невідомо/iu, {
        selector: "span",
      }),
    ).toBeInTheDocument();
    const unavailableHealthCheckTime = within(profileOnlyThread).getByText(
      /unavailable|недоступно/iu,
      { selector: '[data-time-role="connector_health_check"]' },
    );
    expect(unavailableHealthCheckTime).not.toHaveAttribute("data-observed-at");
    expect(
      within(profileOnlyThread).getByText(/unknown|невідомо/iu, {
        selector: '[data-time-role="source_as_of"]',
      }),
    ).toBeInTheDocument();
    expect(
      within(thread).getByTestId("freshness-thread-run-items-tax-ledger"),
    ).toHaveTextContent(/run candidates and plans:\s*1/iu);
    expect(
      within(profileOnlyThread).getByTestId(
        "freshness-thread-run-items-profile-only",
      ),
    ).toHaveTextContent(/run candidates and plans:\s*unavailable/iu);
    expect(
      within(selectedZeroThread).getByTestId(
        "freshness-thread-run-items-selected-zero",
      ),
    ).toHaveTextContent(/run candidates and plans:\s*0/iu);
    expect(panel).not.toHaveTextContent(/derived facts|\bvolume\b/iu);
    expect(screen.getByTestId("freshness-thread-fill-tax-ledger")).toHaveClass(
      "bg-muted",
    );
    expect(
      screen.getByTestId("freshness-thread-fill-tax-ledger"),
    ).toHaveAttribute("aria-hidden", "true");
    expect(screen.getByText(/governing lag/i)).toHaveClass("text-muted");
  });
});
