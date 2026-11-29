import { screen, within } from "@testing-library/react";

import type { GovernanceDebugPayload } from "@/api/validators";
import { renderWithProviders } from "@/test/render";

import GovernanceReport from "./GovernanceReport";

describe("GovernanceReport", () => {
  it.each([
    {
      name: "a linked report does not imply execution",
      legal_executed: null,
      links: {
        legal_report_ref: {
          artifact_id: "sha256:legal-report",
          kind: "lex.legal_report",
          media_type: "application/json",
        },
      },
      execution: "unknown",
      reference: "sha256:legal-report",
    },
    {
      name: "an observed skip is shown as not run",
      legal_executed: false,
      links: {},
      execution: "not_run",
      reference: "Unknown",
    },
    {
      name: "missing execution and reference stay unknown",
      legal_executed: undefined,
      links: {},
      execution: "unknown",
      reference: "Unknown",
    },
    {
      name: "a selected execution never implies finding verification",
      legal_executed: true,
      links: {
        legal_report_ref: {
          artifact_id: "sha256:legal-report",
          kind: "lex.legal_report",
          media_type: "application/json",
        },
      },
      execution: "executed",
      reference: "sha256:legal-report",
    },
    {
      name: "execution without a published reference keeps reference unknown",
      legal_executed: true,
      links: {},
      execution: "executed",
      reference: "Unknown",
    },
  ])("$name", ({ legal_executed, links, execution, reference }) => {
    const data = {
      legal_executed,
      links,
      verdict: "candidate",
    } as GovernanceDebugPayload["debug"];

    renderWithProviders(<GovernanceReport data={data} />);

    expect(
      within(
        screen.getByRole("group", { name: "Legal check execution" }),
      ).getByText(execution),
    ).toBeInTheDocument();
    expect(
      within(
        screen.getByRole("group", { name: "Legal report reference" }),
      ).getByText(reference),
    ).toBeInTheDocument();
    expect(
      within(
        screen.getByRole("group", { name: "Finding verification" }),
      ).getByText("Not established"),
    ).toBeInTheDocument();
    expect(screen.queryAllByText("sha256:legal-report")).toHaveLength(
      reference === "sha256:legal-report" ? 1 : 0,
    );
  });

  it("keeps open owner severity opaque and runtime novelty unrecognized", () => {
    const data = {
      issues: [
        { code: "known", message: "Known blocker", severity: "fail" },
        {
          code: "novel",
          message: "Novel owner severity",
          severity: "future_owner_severity",
        },
      ],
      verdict: "candidate",
    } as GovernanceDebugPayload["debug"];

    renderWithProviders(<GovernanceReport data={data} />);

    expect(screen.getByText("fail")).toHaveAttribute(
      "data-authority-recognition",
      "unrecognized",
    );
    expect(screen.getByText("fail")).toHaveAttribute(
      "data-presentation-tone",
      "neutral",
    );
    expect(screen.getByText("future_owner_severity")).toHaveAttribute(
      "data-authority-recognition",
      "unrecognized",
    );
    expect(screen.getByText("future_owner_severity")).toHaveAttribute(
      "data-presentation-tone",
      "neutral",
    );
  });
});
