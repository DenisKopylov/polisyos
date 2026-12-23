import type { ProjectionFreshness } from "@polisyos/runtime-api-client";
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

  it("localizes DecisionValidity review_required separately from a contested epoch", () => {
    render(
      <TimeSemanticsLabel
        epochSemantics={{
          asOf: null,
          asOfReason: "owner_time_not_established",
          currentEpochRef: null,
          epochRefs: [],
          kind: "admitted",
          projectionSemanticHash: `sha256:${"b".repeat(64)}`,
          revalidationRequired: true,
          status: "contested",
          validityStatus: "review_required",
        }}
        validAt={null}
        txAt={null}
      />,
    );

    expect(screen.getByTestId("time-semantics-epoch-status")).toHaveTextContent(
      /contested/u,
    );
    const validity = screen.getByTestId("time-semantics-validity");
    expect(validity).toHaveTextContent(/Decision validity:\s*Review required/u);
    expect(validity).toHaveAttribute("data-raw-value", "review_required");
    expect(screen.getByTestId("time-semantics-as-of")).toHaveTextContent(
      /Time not established by the owner/u,
    );
    expect(screen.getByTestId("time-semantics-valid-at")).toHaveTextContent(
      /unknown/u,
    );
  });

  it.each(["approved", "constructor", "toString", "__proto__"])(
    "keeps unrecognized DecisionValidity value %s opaque",
    (rawStatus) => {
      render(
        <TimeSemanticsLabel
          epochSemantics={{
            asOf: "2026-07-20T12:00:00Z",
            asOfReason: null,
            currentEpochRef: `sha256:${"a".repeat(64)}`,
            epochRefs: [],
            kind: "admitted",
            projectionSemanticHash: `sha256:${"b".repeat(64)}`,
            revalidationRequired: false,
            status: "contested",
            validityStatus: rawStatus,
          }}
        />,
      );

      const validity = screen.getByTestId("time-semantics-validity");
      expect(validity).toHaveAttribute("data-raw-value", rawStatus);
      expect(validity).toHaveAttribute(
        "data-value-recognition",
        "unrecognized",
      );
      expect(validity).toHaveTextContent(
        "Unrecognized DecisionValidity status",
      );
      expect(validity).toHaveTextContent(rawStatus);
      expect(validity).not.toHaveTextContent(/^Approved$/u);
      expect(
        screen.getByTestId("time-semantics-epoch-status"),
      ).toHaveTextContent(/contested/u);
    },
  );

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
    expect(screen.getByTestId("time-semantics-source-as-of")).toHaveTextContent(
      /Source as of:\s*2026-07-19T12:00:00Z/u,
    );
    expect(
      screen.getByTestId("time-semantics-source-time-basis"),
    ).toHaveTextContent(/Source time basis:\s*Source-provided timestamp/u);
  });

  it("labels filesystem modification time without treating it as data validity", () => {
    const payloadAsOf = "2026-07-20T08:00:00Z";
    const sourceModifiedAt = "2026-07-20T09:00:00Z";
    const observedAt = "2026-07-20T09:05:00Z";

    render(
      <TimeSemanticsLabel
        epochSemantics={epochNonreceipt()}
        freshness={{
          basis: "filesystem_mtime",
          observed_at: observedAt,
          source_as_of: sourceModifiedAt,
          state: "observed",
        }}
        payloadAsOf={payloadAsOf}
      />,
    );

    expect(
      screen.getByTestId("time-semantics-payload-as-of"),
    ).toHaveTextContent(payloadAsOf);
    expect(screen.getByTestId("time-semantics-source-as-of")).toHaveTextContent(
      /Source file modified at:/u,
    );
    expect(screen.getByTestId("time-semantics-source-as-of")).toHaveTextContent(
      sourceModifiedAt,
    );
    expect(
      screen.getByTestId("time-semantics-source-time-basis"),
    ).toHaveTextContent(
      "The file modification time does not establish when the underlying data became valid.",
    );
    expect(
      screen.getByTestId("time-semantics-source-time-basis"),
    ).toHaveAttribute("data-raw-value", "filesystem_mtime");
    expect(screen.getByTestId("time-semantics-observed-at")).toHaveTextContent(
      observedAt,
    );
    expect(screen.getByTestId("time-semantics-epoch")).toHaveTextContent(
      "Epoch not established",
    );
  });

  it("keeps a separately supplied source time unverified under request observation", () => {
    const observedAt = "2026-07-20T09:05:00Z";
    const reportedAt = "2026-07-20T08:45:00Z";
    render(
      <TimeSemanticsLabel
        freshness={{
          basis: "request_observation",
          state: "observed",
          observed_at: observedAt,
          source_as_of: reportedAt,
        }}
      />,
    );
    const source = screen.getByTestId("time-semantics-source-as-of");
    expect(source).toHaveTextContent("Reported source time (unverified)");
    expect(source).toHaveTextContent(reportedAt);
    expect(source).not.toHaveTextContent(observedAt);
    expect(screen.getByTestId("time-semantics-observed-at")).toHaveTextContent(
      observedAt,
    );
  });

  it("keeps request observation separate from source-reported time", () => {
    const payloadAsOf = "2026-07-20T08:00:00Z";
    const observedAt = "2026-07-20T09:05:00Z";

    render(
      <TimeSemanticsLabel
        epochSemantics={epochNonreceipt()}
        freshness={{
          basis: "request_observation",
          observed_at: observedAt,
          source_as_of: observedAt,
          state: "artifact_missing",
        }}
        payloadAsOf={payloadAsOf}
      />,
    );

    expect(
      screen.getByTestId("time-semantics-payload-as-of"),
    ).toHaveTextContent(payloadAsOf);
    expect(screen.getByTestId("time-semantics-source-as-of")).toHaveTextContent(
      /Source as of:\s*unknown/u,
    );
    expect(
      screen.getByTestId("time-semantics-source-time-basis"),
    ).toHaveTextContent(
      "The request observation time does not establish when the underlying data became valid.",
    );
    expect(screen.getByTestId("time-semantics-observed-at")).toHaveTextContent(
      observedAt,
    );
    expect(screen.getByTestId("time-semantics-epoch")).toHaveTextContent(
      "Epoch not established",
    );
  });

  it("leaves an absent freshness basis unknown instead of inferring from timestamps", () => {
    const observedAt = "2026-07-20T09:05:00Z";
    const freshness = {
      observed_at: observedAt,
      source_as_of: observedAt,
      state: "observed",
    } as unknown as ProjectionFreshness;

    render(
      <TimeSemanticsLabel freshness={freshness} payloadAsOf={observedAt} />,
    );

    expect(
      screen.getByTestId("time-semantics-source-time-basis"),
    ).toHaveTextContent(/Source time basis:\s*unknown/u);
    expect(screen.getByTestId("time-semantics-source-as-of")).toHaveTextContent(
      /Source as of:\s*unknown/u,
    );
    expect(screen.getByTestId("time-semantics-observed-at")).toHaveTextContent(
      observedAt,
    );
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
