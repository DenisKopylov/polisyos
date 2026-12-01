import { render, screen } from "@testing-library/react";

import { epochNonreceipt, TimeSemanticsLabel } from "./TimeSemanticsLabel";

describe("TimeSemanticsLabel", () => {
  it("does not present missing epoch evidence as a revalidation exemption", () => {
    const { rerender } = render(
      <TimeSemanticsLabel epochSemantics={epochNonreceipt()} />,
    );
    const temporalList = screen.getByTestId("time-semantics");
    expect(temporalList).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    );
    expect(temporalList).toHaveClass("text-muted-foreground");
    expect(temporalList).toHaveClass("border-[var(--color-status-warning)]");
    expect(temporalList).toHaveClass(
      "bg-[color-mix(in_srgb,var(--color-status-warning)_8%,transparent)]",
    );
    expect(screen.getByTestId("time-semantics-revalidation")).toHaveTextContent(
      /Revalidation:\s*not established/u,
    );

    rerender(
      <TimeSemanticsLabel
        epochSemantics={{
          asOf: null,
          asOfReason: "owner_time_not_established",
          currentEpochRef: null,
          epochRefs: [],
          kind: "admitted",
          projectionSemanticHash: `sha256:${"b".repeat(64)}`,
          revalidationRequired: false,
          status: "not_established",
          validityStatus: null,
        }}
        freshness={{
          basis: "source_timestamp",
          observed_at: "2026-07-20T09:00:00Z",
          source_as_of: "2026-07-19T12:00:00Z",
          state: "observed",
        }}
      />,
    );
    expect(temporalList).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    );
    expect(temporalList).toHaveClass("text-muted-foreground");
    expect(temporalList).toHaveClass("border-[var(--color-status-warning)]");
    expect(temporalList).toHaveClass(
      "bg-[color-mix(in_srgb,var(--color-status-warning)_8%,transparent)]",
    );
    expect(screen.getByTestId("time-semantics-revalidation")).toHaveTextContent(
      /Revalidation:\s*not established/u,
    );
    expect(screen.getByTestId("time-semantics-observed-at")).toHaveTextContent(
      "2026-07-20T09:00:00Z",
    );

    rerender(
      <TimeSemanticsLabel
        epochSemantics={{
          asOf: "2026-07-20T12:00:00Z",
          asOfReason: null,
          currentEpochRef: `sha256:${"a".repeat(64)}`,
          epochRefs: [`sha256:${"a".repeat(64)}`],
          kind: "admitted",
          projectionSemanticHash: `sha256:${"b".repeat(64)}`,
          revalidationRequired: false,
          status: "current",
          validityStatus: "active",
        }}
      />,
    );
    expect(temporalList).toHaveAttribute("data-epoch-status", "current");
    expect(temporalList).toHaveClass("text-muted-foreground");
    expect(temporalList).toHaveClass("border-[var(--color-status-approved)]");
    expect(temporalList).not.toHaveClass(
      "bg-[color-mix(in_srgb,var(--color-status-warning)_8%,transparent)]",
    );
    expect(screen.getByTestId("time-semantics-revalidation")).toHaveTextContent(
      /Revalidation:\s*not required/u,
    );
  });

  it("never maps source observation state to cache-age staleness", () => {
    render(
      <TimeSemanticsLabel
        freshness={{
          basis: "source_timestamp",
          observed_at: "2026-07-20T09:00:00Z",
          source_as_of: "2026-07-19T12:00:00Z",
          state: "observed",
        }}
      />,
    );

    expect(screen.getByTestId("time-semantics-source-state")).toHaveTextContent(
      /Source state:\s*observed/u,
    );
    expect(screen.getByTestId("time-semantics-cache-age")).toHaveTextContent(
      /Cache age:\s*unknown \(unrecognized\)/u,
    );
    expect(
      screen.getByTestId("time-semantics-cache-age"),
    ).not.toHaveTextContent(/stale/iu);
  });

  it("renders caller-owned temporal entries inside the semantic list", () => {
    render(
      <TimeSemanticsLabel>
        <div data-testid="owned-temporal-entry">
          <dt>Owner posture:</dt>
          <dd>owner projection</dd>
        </div>
      </TimeSemanticsLabel>,
    );

    expect(screen.getByTestId("owned-temporal-entry")).toHaveTextContent(
      "owner projection",
    );
  });
});
