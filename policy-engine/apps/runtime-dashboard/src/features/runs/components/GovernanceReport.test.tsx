import { act, screen, within } from "@testing-library/react";

import type { GovernanceDebugPayload } from "@/api/validators";
import { renderWithProviders } from "@/test/render";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { LOCALE_STORAGE_KEY, type ProductLocale } from "@/shared/i18n/locale";

import ukCatalog from "@/shared/i18n/locales/uk.json" with { type: "json" };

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

  it.each<{
    name: string;
    data: Partial<GovernanceDebugPayload["debug"]>;
    state: string;
    source: string;
    message: string;
    displayedCount: string;
  }>([
    {
      name: "an unlinked zero remains unknown",
      data: { issue_summary: { blocker_count: 0 } },
      state: "unknown",
      source: "unavailable",
      message:
        "The report is unavailable. It is unknown whether anything blocks the decision.",
      displayedCount: "Unknown",
    },
    {
      name: "an incomplete linked report remains unknown",
      data: {
        report_ref: {
          artifact_id: "same-report",
          kind: "scientist.governance_report",
          media_type: "application/json",
        },
      },
      state: "unknown",
      source: "report",
      message: "The number of blocking issues in the report is unknown.",
      displayedCount: "Unknown",
    },
    {
      name: "a zero cannot clear unclassified findings",
      data: {
        issue_summary: { blocker_count: 0, unknown_count: 1 },
        report_ref: {
          artifact_id: "same-report",
          kind: "scientist.governance_report",
          media_type: "application/json",
        },
      },
      state: "unknown",
      source: "report",
      message: "The number of blocking issues in the report is unknown.",
      displayedCount: "Unknown",
    },
    {
      name: "a known blocker survives an unclassified finding",
      data: {
        issue_summary: { blocker_count: 1, unknown_count: 1 },
        report_ref: {
          artifact_id: "same-report",
          kind: "scientist.governance_report",
          media_type: "application/json",
        },
      },
      state: "blocked",
      source: "report",
      message: "Blocking issues in the report · 1",
      displayedCount: "1",
    },
    {
      name: "a report zero with an omitted unknown count remains unresolved",
      data: {
        issue_summary: { blocker_count: 0 },
        report_ref: {
          artifact_id: "same-report",
          kind: "scientist.governance_report",
          media_type: "application/json",
        },
      },
      state: "unknown",
      source: "report",
      message: "The number of blocking issues in the report is unknown.",
      displayedCount: "Unknown",
    },
    {
      name: "an explicit report zero is described as no blockers",
      data: {
        issue_summary: { blocker_count: 0, unknown_count: 0 },
        report_ref: {
          artifact_id: "same-report",
          kind: "scientist.governance_report",
          media_type: "application/json",
        },
      },
      state: "no_blockers_reported",
      source: "report",
      message: "No governance blockers reported",
      displayedCount: "0",
    },
    {
      name: "a positive report count remains blocked",
      data: {
        issue_summary: { blocker_count: 1 },
        report_ref: {
          artifact_id: "same-report",
          kind: "scientist.governance_report",
          media_type: "application/json",
        },
      },
      state: "blocked",
      source: "report",
      message: "Blocking issues in the report · 1",
      displayedCount: "1",
    },
    {
      name: "a positive packet fallback count remains blocked",
      data: {
        fallback_from_decision_packet: true,
        issue_summary: { blocker_count: 1 },
      },
      state: "blocked",
      source: "packet_fallback",
      message: "Blocking issues in the decision packet · 1",
      displayedCount: "1",
    },
  ])("$name", ({ data, state, source, message, displayedCount }) => {
    renderWithProviders(
      <GovernanceReport
        data={{
          run_id: "R_debug_governance_presence",
          source_kind: "core_run",
          ...data,
        }}
      />,
    );

    const status = screen.getByRole("status", {
      name: message,
    });
    expect(status).toHaveAttribute("data-governance-blocker-state", state);
    expect(status).toHaveAttribute("data-governance-blocker-source", source);
    expect(status).toHaveTextContent(message);
    expect(status).not.toHaveTextContent(/approved|passed|publishable/i);
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Blockers" })).toHaveTextContent(
      displayedCount,
    );
  });

  it("does not fill in missing packet counts from an empty issues list", () => {
    const data: GovernanceDebugPayload["debug"] = {
      run_id: "same-run",
      source_kind: "core_run",
      fallback_from_decision_packet: true,
      issues: [],
    };
    renderWithProviders(<GovernanceReport data={data} />);
    const unclassified = screen.getByRole("group", { name: "Unknown" });
    expect(within(unclassified).getAllByText("Unknown")).toHaveLength(2);
    expect(unclassified).not.toHaveTextContent("0");
  });

  it.each([
    [
      null,
      "The report is unavailable. It is unknown whether anything blocks the decision.",
      "Звіт недоступний. Невідомо, чи є перешкоди для рішення.",
    ],
    [
      0,
      "No governance blockers reported",
      "У\u00a0звіті не зазначено перешкод для рішення",
    ],
    [
      "unclassified",
      "The number of blocking issues in the report is unknown.",
      "Кількість перешкод для рішення у\u00a0звіті невідома.",
    ],
    [
      1,
      "Blocking issues in the report · 1",
      "Перешкоди для рішення у\u00a0звіті · 1",
    ],
  ] as const)(
    "keeps the action and source unchanged across languages for %s",
    (value, en, uk) => {
      let setLocale: ((locale: ProductLocale) => void) | undefined;
      function LocaleSetterCapture() {
        setLocale = useI18n().setLocale;
        return null;
      }

      const data: GovernanceDebugPayload["debug"] = {
        run_id: "R_debug_governance_presence",
        source_kind: "core_run",
        ...(value === null
          ? {}
          : {
              issue_summary:
                value === "unclassified"
                  ? { unknown_count: 1 }
                  : { blocker_count: value, unknown_count: 0 },
              report_ref: {
                artifact_id: "same-report",
                kind: "scientist.governance_report",
                media_type: "application/json",
              },
            }),
      };
      window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
      const view = renderWithProviders(
        <>
          <LocaleSetterCapture />
          <GovernanceReport data={data} />
        </>,
      );
      const status = screen.getByRole("status", { name: en });
      const stateBefore = status.getAttribute("data-governance-blocker-state");
      const sourceBefore = status.getAttribute(
        "data-governance-blocker-source",
      );
      expect(status).toHaveTextContent(en);
      expect(screen.queryByRole("button")).not.toBeInTheDocument();
      act(() => setLocale?.("uk"));
      const translatedStatus = screen.getByRole("status", { name: uk });
      expect(translatedStatus.textContent).toBe(uk);
      expect(translatedStatus).toHaveAttribute(
        "data-governance-blocker-state",
        stateBefore,
      );
      expect(translatedStatus).toHaveAttribute(
        "data-governance-blocker-source",
        sourceBefore,
      );
      expect(screen.queryByRole("button")).not.toBeInTheDocument();

      view.unmount();
      window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    },
  );

  it("rejects a publication promise substituted for an observed zero in one language", () => {
    const labels = ukCatalog.panels.governance.blockerStatus;
    const original = labels.noBlockersReported;
    const previousLocale = window.localStorage.getItem(LOCALE_STORAGE_KEY);
    try {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, "uk");
      labels.noBlockersReported = "Можна публікувати";
      renderWithProviders(
        <GovernanceReport
          data={{
            run_id: "R_debug_governance_presence",
            source_kind: "core_run",
            issue_summary: { blocker_count: 0, unknown_count: 0 },
            report_ref: {
              artifact_id: "same-report",
              kind: "scientist.governance_report",
              media_type: "application/json",
            },
          }}
        />,
      );
      const status = screen.getByRole("status", {
        name: "У\u00a0звіті не зазначено перешкод для рішення",
      });
      expect(status).toHaveTextContent(original);
      expect(status).toHaveAttribute(
        "data-governance-blocker-state",
        "no_blockers_reported",
      );
      expect(
        screen.queryByText(labels.noBlockersReported),
      ).not.toBeInTheDocument();
      expect(screen.queryByRole("button")).not.toBeInTheDocument();
    } finally {
      labels.noBlockersReported = original;
      if (previousLocale === null)
        window.localStorage.removeItem(LOCALE_STORAGE_KEY);
      else window.localStorage.setItem(LOCALE_STORAGE_KEY, previousLocale);
    }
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
