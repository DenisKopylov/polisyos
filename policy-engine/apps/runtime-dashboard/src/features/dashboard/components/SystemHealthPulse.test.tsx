import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/test/render";

import {
  createSystemHealthDisplayState,
  SystemHealthPulse,
} from "./SystemHealthPulse";

describe("SystemHealthPulse", () => {
  it("reports no established health state when there are no checks", () => {
    renderWithProviders(<SystemHealthPulse checks={[]} />);

    const overall = screen.getByTestId("system-health-overall");
    expect(overall).toHaveAttribute("data-health-state", "unknown");
    expect(overall).toHaveAttribute(
      "aria-label",
      "Status of monitored services: Not established",
    );
    expect(
      screen.getByText("Status of monitored services: Not established"),
    ).toBeVisible();
  });

  it.each([
    ["all healthy", ["healthy"], "healthy"],
    ["includes an unknown check", ["healthy", "unknown"], "unknown"],
    ["includes a degraded check", ["healthy", "degraded"], "degraded"],
    ["includes a failed check", ["healthy", "down"], "down"],
  ] as const)(
    "aggregates %s according to the reported checks",
    (_label, statuses, expected) => {
      renderWithProviders(
        <SystemHealthPulse
          checks={statuses.map((status, index) => ({
            id: `service-${index}`,
            label: `Service ${index}`,
            status: createSystemHealthDisplayState(status),
          }))}
        />,
      );

      expect(screen.getByTestId("system-health-overall")).toHaveAttribute(
        "data-health-state",
        expected,
      );
    },
  );

  it("keeps telemetry health labels outside authority slots", () => {
    renderWithProviders(
      <SystemHealthPulse
        checks={[
          {
            id: "runtime",
            label: "Runtime",
            status: createSystemHealthDisplayState("healthy"),
          },
        ]}
      />,
    );

    expect(screen.getByTestId("system-health-overall")).toHaveAttribute(
      "data-authority-purpose",
      "telemetry",
    );
    expect(screen.getByRole("group", { name: "Runtime" })).toHaveAttribute(
      "data-health-state",
      "healthy",
    );
  });
});
