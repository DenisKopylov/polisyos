import { act, screen, within } from "@testing-library/react";

import { useArtifactContent } from "@/api/hooks/useArtifactContent";
import { useArtifactManifest } from "@/api/hooks/useArtifactManifest";

import type { GovernanceDebugPayload } from "@/api/validators";
import { renderWithProviders } from "@/test/render";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { LOCALE_STORAGE_KEY, type ProductLocale } from "@/shared/i18n/locale";

import ukCatalog from "@/shared/i18n/locales/uk.json" with { type: "json" };

import GovernanceReport from "./GovernanceReport";

vi.mock("@/api/hooks/useArtifactContent", () => ({
  useArtifactContent: vi.fn(),
}));
vi.mock("@/api/hooks/useArtifactManifest", () => ({
  useArtifactManifest: vi.fn(),
}));

const useArtifactContentMock = vi.mocked(useArtifactContent);
const useArtifactManifestMock = vi.mocked(useArtifactManifest);

describe("GovernanceReport", () => {
  beforeEach(() => {
    useArtifactContentMock.mockReturnValue({
      data: undefined,
      isError: false,
      isPending: false,
      isFetching: false,
      isSuccess: false,
    } as unknown as ReturnType<typeof useArtifactContent>);
    useArtifactManifestMock.mockReturnValue({
      data: undefined,
      isError: false,
      isSuccess: false,
    } as unknown as ReturnType<typeof useArtifactManifest>);
  });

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
    } as unknown as GovernanceDebugPayload["debug"];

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

  const artifactProfile = `sha256:${"a".repeat(64)}`;
  const reportRef = {
    artifact_id: "sha256:normative-report",
    kind: "lex.normative_applicability_report",
    media_type: "application/json",
    manifest_profile_sha256: artifactProfile,
  };

  function normativePreview(
    coverageStatus: string,
    overrides: Record<string, unknown> = {},
    conflicts: unknown[] = [],
  ) {
    return {
      schema_version: "policyos.lex.normative_applicability_report.v1",
      retrieval_status: "completed",
      target_context: { jurisdiction: "US-CA", as_of: "2026-01-01" },
      legal_corpus_snapshot: {},
      legal_source_coverage: {
        schema_version: "policyos.lex.selected_legal_source_coverage.v1",
        status: coverageStatus,
        authoritative_for: "selected_legal_source_coverage",
        may_not_use_for: [
          "legal_effect",
          "institutional_authority",
          "publication",
        ],
        review_ref: {
          artifact_id: "sha256:review",
          kind: "lex.corpus_review",
          media_type: "application/json",
          manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
        },
        scope: {},
        request: {
          profile_ref: {
            artifact_id: "sha256:profile",
            kind: "lex.corpus_review_profile",
            media_type: "application/json",
            manifest_profile_sha256: `sha256:${"c".repeat(64)}`,
          },
          relation_refs: [],
          action_ids: ["action-1"],
          start: "2026-01-01",
          end: "2026-12-31",
          knowledge_cutoff: "2026-01-01T00:00:00Z",
        },
        inventory: { requirement_count: 0, requirements: [] },
        segments: [
          {
            action_coverage: { "action-1": "verified_source_basis" },
            required_by_action: { "action-1": ["requirement-1"] },
          },
        ],
        unexpected_relation_refs: [],
        refused_relations: {},
      },
      conflicts,
      summary: { candidate_norm_count: 2 },
      issues: [],
      ...overrides,
    };
  }

  function mockNormativeContent(
    preview: unknown,
    {
      artifactId = reportRef.artifact_id,
      error = false,
      reviewInput = true,
    }: { artifactId?: string; error?: boolean; reviewInput?: boolean } = {},
  ) {
    useArtifactContentMock.mockReturnValue({
      data: {
        artifact: {
          artifact_id: artifactId,
          manifest_profile_sha256: artifactProfile,
          kind: reportRef.kind,
          media_type: reportRef.media_type,
          mode: "json",
          truncated: false,
          preview,
        },
      },
      isError: error,
      isPending: false,
      isFetching: false,
      isSuccess: !error,
    } as unknown as ReturnType<typeof useArtifactContent>);
    useArtifactManifestMock.mockReturnValue({
      data: {
        artifact: {
          artifact_id: reportRef.artifact_id,
          manifest_profile_sha256: artifactProfile,
          kind: reportRef.kind,
          media_type: reportRef.media_type,
          inputs: reviewInput
            ? [
                {
                  artifact_id: "sha256:review",
                  manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
                  role: "legal_corpus_review",
                },
              ]
            : [],
        },
      },
      isError: false,
      isSuccess: true,
    } as unknown as ReturnType<typeof useArtifactManifest>);
  }

  it.each([
    [
      "verified within declared scope",
      "verified_within_declared_scope",
      "Reviewed within declared scope",
    ],
    ["limited source coverage", "limited", "Limited"],
    [
      "contested source evidence",
      "verified_within_declared_scope",
      "Contested",
    ],
  ])(
    "shows bounded applicability state for %s",
    (_name, coverageStatus, expected) => {
      mockNormativeContent(
        normativePreview(
          coverageStatus,
          {},
          expected === "Contested" ? [{ code: "source_conflict" }] : [],
        ),
      );

      renderWithProviders(
        <GovernanceReport
          data={
            {
              links: { normative_applicability_report_ref: reportRef },
            } as unknown as GovernanceDebugPayload["debug"]
          }
        />,
      );

      const group = screen.getByRole("group", {
        name: "Normative applicability report",
      });
      expect(within(group).getByText(expected)).toBeInTheDocument();
      expect(
        within(group).getByText("Report ref: sha256:normative-report"),
      ).toBeInTheDocument();
      expect(within(group).getByText("US-CA")).toBeInTheDocument();
      expect(within(group).getByText("2026-01-01")).toBeInTheDocument();
      const timeSemantics = within(group).getByTestId("time-semantics");
      expect(timeSemantics).toHaveAttribute(
        "data-epoch-status",
        "not_established",
      );
      expect(
        within(timeSemantics).getByTestId("time-semantics-payload-as-of"),
      ).toHaveAttribute("data-raw-value", "");
      expect(
        within(group).getByText(
          "This report is evidence for review. It does not grant legal authority or publication permission.",
        ),
      ).toBeInTheDocument();
    },
  );

  it("keeps an explicit normative instant at its supplied precision and zone", () => {
    const preview = normativePreview("limited");
    preview.target_context.as_of = "2026-01-01T09:30:00-08:00";
    mockNormativeContent(preview);
    renderWithProviders(
      <GovernanceReport
        data={
          {
            links: { normative_applicability_report_ref: reportRef },
          } as unknown as GovernanceDebugPayload["debug"]
        }
      />,
    );

    const group = screen.getByRole("group", {
      name: "Normative applicability report",
    });
    const timeSemantics = within(group).getByTestId("time-semantics");
    const payloadAsOf = within(timeSemantics).getByTestId(
      "time-semantics-payload-as-of",
    );
    expect(payloadAsOf).toHaveTextContent("2026-01-01T09:30:00-08:00");
    expect(payloadAsOf).toHaveAttribute(
      "data-raw-value",
      "2026-01-01T09:30:00-08:00",
    );
    expect(timeSemantics).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    );
  });

  it.each([
    [
      "missing review receipt",
      normativePreview("verified_within_declared_scope", {
        legal_source_coverage: {
          schema_version: "policyos.lex.selected_legal_source_coverage.v1",
          status: "verified_within_declared_scope",
        },
      }),
      "Not established",
    ],
    [
      "failed retrieval",
      normativePreview("verified_within_declared_scope", {
        retrieval_status: "retrieval_failed",
      }),
      "Not established",
    ],
    [
      "unrecognized retrieval result",
      normativePreview("verified_within_declared_scope", {
        retrieval_status: "future_status",
      }),
      "Not established",
    ],
    [
      "no relevant norm found",
      normativePreview("verified_within_declared_scope", {
        retrieval_status: "no_relevant_norm_found",
      }),
      "Not established",
    ],
    [
      "missing retrieval source",
      normativePreview("verified_within_declared_scope", {
        retrieval_status: "missing_store",
      }),
      "Missing source",
    ],
  ])(
    "does not promote malformed positive coverage: %s",
    (_name, preview, expected) => {
      mockNormativeContent(preview);
      renderWithProviders(
        <GovernanceReport
          data={
            {
              links: { normative_applicability_report_ref: reportRef },
            } as unknown as GovernanceDebugPayload["debug"]
          }
        />,
      );
      const group = screen.getByRole("group", {
        name: "Normative applicability report",
      });
      expect(within(group).getByText(expected)).toBeInTheDocument();
      expect(
        within(group).queryByText("Reviewed within declared scope"),
      ).not.toBeInTheDocument();
    },
  );

  it("requires the exact review ref to be a selected report manifest input", () => {
    mockNormativeContent(normativePreview("verified_within_declared_scope"), {
      reviewInput: false,
    });
    renderWithProviders(
      <GovernanceReport
        data={
          {
            links: { normative_applicability_report_ref: reportRef },
          } as unknown as GovernanceDebugPayload["debug"]
        }
      />,
    );
    const group = screen.getByRole("group", {
      name: "Normative applicability report",
    });
    expect(within(group).getByText("Not established")).toBeInTheDocument();
    expect(
      within(group).queryByText("Reviewed within declared scope"),
    ).not.toBeInTheDocument();
  });

  it("rejects a content view bound to another artifact and hides stale content on read failure", () => {
    mockNormativeContent(normativePreview("verified_within_declared_scope"), {
      artifactId: "sha256:other-report",
      error: true,
    });
    renderWithProviders(
      <GovernanceReport
        data={
          {
            links: { normative_applicability_report_ref: reportRef },
          } as unknown as GovernanceDebugPayload["debug"]
        }
      />,
    );
    const group = screen.getByRole("group", {
      name: "Normative applicability report",
    });
    expect(
      within(group).getByText("Unavailable or refused"),
    ).toBeInTheDocument();
    expect(within(group).queryByText("US-CA")).not.toBeInTheDocument();
    expect(
      within(group).queryByText("Reviewed within declared scope"),
    ).not.toBeInTheDocument();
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
    } as unknown as GovernanceDebugPayload["debug"];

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
