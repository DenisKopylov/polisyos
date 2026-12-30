import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { queryHelpers, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import type { components } from "@/api/types";
import {
  authorityAbstainingRunPaperPacketFixture,
  runPaperBasisBindingFixture,
  runPaperPacketFixture,
} from "@/test/fixtures/runPaper";
import { candidateCapacityPacketFixture } from "@/test/fixtures/candidateCapacity";
import { formatDate } from "@/shared/i18n/formatters/date";
import { formatNumber } from "@/shared/i18n/formatters/number";
import { evidenceArtifactRefKey } from "@/shared/lib/domain/evidence";

const {
  downloadRunPaperPacketMock,
  locale,
  useAuthzDecisionMock,
  useEpochStalenessMock,
  useRunDetailsMock,
  useRunPaperMock,
} = vi.hoisted(() => ({
  downloadRunPaperPacketMock: vi.fn(),
  locale: { value: "en" as "en" | "uk" },
  useAuthzDecisionMock: vi.fn(),
  useEpochStalenessMock: vi.fn(),
  useRunDetailsMock: vi.fn(),
  useRunPaperMock: vi.fn(),
}));

vi.mock("@/app/authz/AuthzProvider", () => ({
  useAuthzDecision: () => useAuthzDecisionMock(),
}));

vi.mock("@/features/runs/api/useRunPaper", () => ({
  useRunPaper: (...args: unknown[]) => useRunPaperMock(...args),
}));

vi.mock("@/api/hooks/useRunDetails", () => ({
  useRunDetails: (...args: unknown[]) => useRunDetailsMock(...args),
}));

vi.mock("@/features/runs/api/useEpochStaleness", () => ({
  useEpochStaleness: (...args: unknown[]) => useEpochStalenessMock(...args),
}));

vi.mock("@/features/runs/components/runPaperExport", () => ({
  downloadRunPaperPacket: (...args: unknown[]) =>
    downloadRunPaperPacketMock(...args),
}));

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({
    label: (_map: string, value: string) => value,
    locale: locale.value,
    t: (key: string) => key,
  }),
  useOptionalI18n: () => ({ locale: locale.value, t: (key: string) => key }),
}));

vi.mock("@/app/providers/TelemetryProvider", () => ({
  useTelemetryReadyMark: vi.fn(),
}));

vi.mock("@/features/runs/context/RunInspectorContext", () => ({
  RunInspectorProvider: ({ children }: { children: React.ReactNode }) =>
    children,
  useRunInspector: () => ({
    artifactRefs: [],
    blockerCount: 0,
    decisionHeadline: "legacy-local-state-must-not-render",
    decisionScore: {},
    governanceIssues: [],
    run: null,
    runDetailsQuery: { isError: false },
    transportStatus: "legacy",
  }),
}));

vi.mock("@/api/hooks/useRunTimeline", () => ({
  useRunTimeline: () => ({ data: { timeline: { events: [] } } }),
}));

vi.mock("@/api/hooks/useRunErrors", () => ({
  useRunErrors: () => ({ data: { errors: [] } }),
}));

import RunReportPage from "./RunReportPage";

function candidatePacketWithMeasurementBasis(
  mode: components["schemas"]["CapacityMeasurementBasis"]["mode"],
  measuredInputCount: number,
) {
  const packet = candidateCapacityPacketFixture();
  const caseRecord = packet.case_record;
  if (caseRecord.availability !== "candidate_capacity") {
    throw new Error("Fixture must carry the candidate capacity case arm");
  }
  packet.case_record = {
    ...caseRecord,
    measurement_basis: {
      ...caseRecord.measurement_basis,
      mode,
      measured_input_count: measuredInputCount,
    },
  };
  return packet;
}

function renderReport(
  entry = "/runs/run-1/report?paper_projection_hash=pin",
  displayLocale: "en" | "uk" = "en",
) {
  locale.value = displayLocale;
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path="/runs/:runId/report" element={<RunReportPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("RunReportPage", () => {
  beforeEach(() => {
    window.localStorage.setItem("operator-craft", "DS8_BROWSER_LOCAL_SENTINEL");
    useAuthzDecisionMock.mockReset();
    useEpochStalenessMock.mockReset();
    useRunDetailsMock.mockReset();
    useRunPaperMock.mockReset();
    downloadRunPaperPacketMock.mockReset();
    locale.value = "en";
    useAuthzDecisionMock.mockReturnValue({
      can: (permission: string) => permission === "runs.review",
      kind: "verified",
    });
    useEpochStalenessMock.mockReturnValue({ data: undefined });
    useRunDetailsMock.mockReturnValue({
      data: { run: { run_id: "run-1", source_kind: "core_run" } },
      isError: false,
      isLoading: false,
    });
  });

  it("shows the calculated candidates and their exact source revision", () => {
    const packet = candidateCapacityPacketFixture();
    useRunPaperMock.mockReturnValue({
      data: {
        packet,
        rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
      },
      isError: false,
      isLoading: false,
    });

    renderReport();

    const candidate = screen.getByTestId("candidate-capacity");
    expect(
      within(candidate).getByText(
        "pages.runs.report.paper.capacity.candidateOnly",
      ),
    ).toBeVisible();
    expect(within(candidate).getByText("51")).toBeVisible();
    expect(within(candidate).getByText("50")).toBeVisible();
    expect(within(candidate).getAllByText("36")).toHaveLength(2);
    expect(within(candidate).getByText("34")).toBeVisible();
    expect(candidate).toHaveTextContent(
      "pages.runs.report.paper.capacity.limitCodes.no_completion_forecast",
    );
    expect(candidate).toHaveTextContent(
      "pages.runs.report.paper.capacity.limitCodes.no_causal_effect",
    );
    if (packet.case_record.availability !== "candidate_capacity") {
      throw new Error("Fixture must carry the candidate capacity case arm");
    }
    expect(candidate).toHaveTextContent(
      packet.case_record.framing_revision_ref.artifact_id,
    );
  });

  it("links to measured reopening with the complete packet replay tuple", () => {
    const packet = candidatePacketWithMeasurementBasis(
      "declared_inputs_matched",
      2,
    );
    useRunPaperMock.mockReturnValue({
      data: {
        packet,
        rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
      },
      isError: false,
      isLoading: false,
    });

    renderReport();

    const link = screen.getByRole("link", {
      name: "pages.runs.report.paper.capacity.reopenMeasured",
    });
    expect(link).toHaveAttribute("data-print-hidden", "true");
    const target = new URL(
      link.getAttribute("href") ?? "",
      window.location.origin,
    );
    expect(target.pathname).toBe("/compose");
    expect(Object.fromEntries(target.searchParams)).toEqual({
      mode: "nl",
      fromRun: packet.run.run_id,
      reopenMeasured: "1",
      manifest_artifact_id: packet.replay_pins.manifest_artifact_id,
      manifest_schema_version: packet.replay_pins.manifest_schema_version,
      paper_projection_hash: packet.replay_pins.paper_projection_hash,
      paper_projection_rule_version:
        packet.replay_pins.paper_projection_rule_version,
    });
  });

  it.each([
    ["assumptions_only", 2],
    ["author_assignment", 2],
    ["declared_inputs_matched", 0],
  ] as const)(
    "does not offer measured reopening for %s with %i measured inputs",
    (mode, measuredInputCount) => {
      const packet = candidatePacketWithMeasurementBasis(
        mode,
        measuredInputCount,
      );
      useRunPaperMock.mockReturnValue({
        data: {
          packet,
          rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
        },
        isError: false,
        isLoading: false,
      });

      renderReport();

      expect(
        screen.queryByTestId("reopen-measured-capacity"),
      ).not.toBeInTheDocument();
    },
  );

  it.each([
    "different run",
    "changed replay pin",
    "missing replay pin",
  ] as const)(
    "does not offer measured reopening when the packet has a %s",
    (mutation) => {
      const packet = candidatePacketWithMeasurementBasis(
        "declared_inputs_matched",
        2,
      );
      if (mutation === "different run") {
        packet.run = { ...packet.run, run_id: "other-core-run" };
      } else if (mutation === "changed replay pin") {
        packet.replay_pins = {
          ...packet.replay_pins,
          paper_projection_hash: "sha256:" + "f".repeat(64),
        };
      } else {
        packet.replay_pins = {
          ...packet.replay_pins,
          paper_projection_hash: "",
        };
      }
      useRunPaperMock.mockReturnValue({
        data: {
          packet,
          rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
        },
        isError: false,
        isLoading: false,
      });

      renderReport();

      expect(
        screen.queryByTestId("reopen-measured-capacity"),
      ).not.toBeInTheDocument();
    },
  );

  it("does not mount the paper query before verified review authorization", () => {
    useAuthzDecisionMock.mockReturnValue({ kind: "unknown" });
    const { rerender } = renderReport();
    expect(
      screen.getByTestId("run-paper-access-unsettled"),
    ).toBeInTheDocument();
    expect(useRunPaperMock).not.toHaveBeenCalled();
    expect(useRunDetailsMock).not.toHaveBeenCalled();

    useAuthzDecisionMock.mockReturnValue({
      can: () => false,
      kind: "verified",
    });
    rerender(
      <MemoryRouter initialEntries={["/runs/run-1/report"]}>
        <Routes>
          <Route path="/runs/:runId/report" element={<RunReportPage />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(screen.getByTestId("run-paper-access-denied")).toBeInTheDocument();
    expect(useRunPaperMock).not.toHaveBeenCalled();
    expect(useRunDetailsMock).not.toHaveBeenCalled();
  });

  it("resolves the stable route selector before loading Core report consumers", () => {
    useRunDetailsMock.mockReturnValue({
      data: { run: { run_id: "core-attempt-9", source_kind: "core_run" } },
      isError: false,
      isLoading: false,
    });
    useRunPaperMock.mockReturnValue({ isError: false, isLoading: true });

    renderReport("/runs/control-run-alias/report?paper_projection_hash=pin");

    expect(useRunDetailsMock).toHaveBeenCalledWith("control-run-alias", {
      resolveCurrentAlias: true,
    });
    expect(useRunPaperMock).toHaveBeenCalledWith(
      "core-attempt-9",
      "?paper_projection_hash=pin",
    );
    expect(useEpochStalenessMock).toHaveBeenCalledWith({
      runId: "core-attempt-9",
    });
  });

  it("keeps query loading and errors separate from a limited packet basis", () => {
    const packet = runPaperPacketFixture({
      basis_binding: runPaperBasisBindingFixture("limited"),
    });
    const data = {
      packet,
      rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
    };

    useRunPaperMock.mockReturnValue({
      data: undefined,
      isError: false,
      isLoading: true,
    });
    const { rerender } = renderReport();

    expect(screen.queryByTestId("run-report-page")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("run-paper-status-projection"),
    ).not.toBeInTheDocument();

    useRunPaperMock.mockReturnValue({ data, isError: true, isLoading: false });
    rerender(
      <MemoryRouter
        initialEntries={["/runs/run-1/report?paper_projection_hash=pin"]}
      >
        <Routes>
          <Route path="/runs/:runId/report" element={<RunReportPage />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(screen.getByText("pages.runs.unavailableRun")).toBeVisible();
    expect(screen.queryByTestId("run-report-page")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("run-paper-status-projection"),
    ).not.toBeInTheDocument();

    useRunPaperMock.mockReturnValue({ data, isError: false, isLoading: false });
    rerender(
      <MemoryRouter
        initialEntries={["/runs/run-1/report?paper_projection_hash=pin"]}
      >
        <Routes>
          <Route path="/runs/:runId/report" element={<RunReportPage />} />
        </Routes>
      </MemoryRouter>,
    );

    const projection = screen.getByTestId("run-paper-status-projection");
    expect(screen.getByTestId("run-report-page")).toBeInTheDocument();
    expect(projection).toHaveAttribute(
      "data-run-paper-projection-hash",
      packet.projection_hash,
    );
    const timeSemantics = within(projection).getByTestId("time-semantics");
    expect(timeSemantics).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    );
    expect(
      within(timeSemantics).getByTestId("time-semantics-payload-as-of"),
    ).toHaveAttribute("data-raw-value", "");
    const facts = queryHelpers
      .queryAllByAttribute("data-run-paper-status-fact", projection, /.*/)
      .map((element) =>
        JSON.parse(
          element.getAttribute("data-run-paper-status-value") ?? "null",
        ),
      );
    expect(facts).toContainEqual({
      path: "/basis_binding/binding_status",
      value: "limited",
    });
    expect(facts).toContainEqual({
      path: "/basis_binding/claim_currentness",
      value: "not_established",
    });
    expect(facts).toContainEqual({
      path: "/basis_binding/decision_validity_evaluated_at",
      value: "2026-08-21T10:00:45Z",
    });
    expect(facts).toContainEqual({
      path: "/basis_binding/may_authorize",
      value: false,
    });
  });

  it("withholds Core report consumers until a typed Core identity is available", () => {
    useRunDetailsMock.mockReturnValue({
      data: { run: { run_id: "other-owner-run", source_kind: "control_run" } },
      isError: false,
      isLoading: false,
    });

    renderReport("/runs/control-run-alias/report");

    expect(useRunPaperMock).not.toHaveBeenCalled();
    expect(useEpochStalenessMock).not.toHaveBeenCalled();
  });

  it("withholds cached Core report data while the stable alias is being refreshed", () => {
    useRunDetailsMock.mockReturnValue({
      data: { run: { run_id: "core-attempt-1", source_kind: "core_run" } },
      isError: false,
      isFetching: true,
      isLoading: false,
    });

    renderReport("/runs/control-run-alias/report");

    expect(useRunPaperMock).not.toHaveBeenCalled();
    expect(useEpochStalenessMock).not.toHaveBeenCalled();
  });

  it("renders only packet facts and exports the exact captured bytes", async () => {
    const user = userEvent.setup();
    const packet = runPaperPacketFixture();
    const rawPacketBytes = new TextEncoder().encode(
      ` ${JSON.stringify(packet)}\n`,
    );
    useRunPaperMock.mockReturnValue({
      data: { packet, rawPacketBytes },
      isError: false,
      isLoading: false,
    });

    renderReport();

    const documentRoot = screen.getByTestId("run-paper-document");
    expect(documentRoot).toHaveAttribute("data-print-document", "true");
    const identity = within(documentRoot).getByTestId("run-paper-identity");
    const timeSemantics = within(documentRoot).getByTestId(
      "run-paper-time-semantics",
    );
    expect(
      within(identity).queryByTestId("time-semantics-valid-at"),
    ).not.toBeInTheDocument();
    expect(
      within(timeSemantics).getByTestId("time-semantics-valid-at"),
    ).toBeInTheDocument();
    expect(
      within(timeSemantics).getByTestId("time-semantics-valid-at"),
    ).toHaveTextContent("epochChrome.valueUnknown");
    expect(documentRoot).toHaveTextContent("artifact_missing");
    expect(documentRoot).toHaveTextContent("producer_missing");
    expect(documentRoot).toHaveTextContent("case-record-not-run-bound");
    expect(documentRoot).toHaveTextContent("team-runtime");
    expect(documentRoot).toHaveTextContent(packet.run.status);
    expect(documentRoot).toHaveTextContent(packet.run.run_terminality);
    expect(documentRoot).toHaveTextContent(packet.projection_hash);
    expect(documentRoot).not.toHaveTextContent("DS8_BROWSER_LOCAL_SENTINEL");
    expect(documentRoot).not.toHaveTextContent(
      "legacy-local-state-must-not-render",
    );
    expect(within(documentRoot).queryAllByRole("button")).toHaveLength(0);
    expect(within(documentRoot).queryAllByRole("textbox")).toHaveLength(0);
    expect(within(documentRoot).queryAllByRole("combobox")).toHaveLength(0);
    expect(within(documentRoot).queryAllByRole("slider")).toHaveLength(0);
    const links = within(documentRoot).getAllByRole("link");
    expect(links).toHaveLength(packet.artifact_links.length);
    expect(links[0]).toHaveAttribute("href", packet.artifact_links[0].href);
    expect(links[0]).toHaveAttribute("data-paper-link-eligible", "true");

    await user.click(
      screen.getByRole("button", { name: "pages.runs.report.exportMachine" }),
    );
    expect(downloadRunPaperPacketMock).toHaveBeenCalledTimes(1);
    expect(downloadRunPaperPacketMock).toHaveBeenCalledWith(
      packet.run.run_id,
      rawPacketBytes,
    );
    expect(useRunPaperMock).toHaveBeenCalledWith(
      "run-1",
      "?paper_projection_hash=pin",
    );
    expect(useRunPaperMock).toHaveBeenCalledTimes(1);
    expect(screen.queryAllByTestId("run-paper-document")).toHaveLength(1);
  });

  it.each(["en", "uk"] as const)(
    "formats typed timestamps and duration for %s without changing the machine source",
    async (displayLocale) => {
      const user = userEvent.setup();
      const packet = runPaperPacketFixture();
      const rawPacketBytes = new TextEncoder().encode(
        ` ${JSON.stringify(packet)}\n`,
      );
      useRunPaperMock.mockReturnValue({
        data: { packet, rawPacketBytes },
        isError: false,
        isLoading: false,
      });

      renderReport(undefined, displayLocale);

      const documentRoot = screen.getByTestId("run-paper-document");
      const paperValue = (field: string) => {
        const fact = queryHelpers.queryByAttribute(
          "data-run-paper-field",
          documentRoot,
          field,
        );
        if (!fact) {
          throw queryHelpers.getElementError(
            `Missing run-paper field ${field}`,
            documentRoot,
          );
        }
        return within(fact).getByRole("definition");
      };
      const startedValue = paperValue("run.started_at");
      const durationValue = paperValue("run.duration_ms");
      const expectedDate = formatDate(packet.run.started_at, displayLocale, {
        day: "numeric",
        hour: "numeric",
        minute: "2-digit",
        month: "short",
        second: "2-digit",
        timeZone: "UTC",
        timeZoneName: "short",
        year: "numeric",
      });
      expect(startedValue.textContent).toBe(expectedDate);
      expect(startedValue.textContent).not.toBe(packet.run.started_at);
      expect(durationValue.textContent).toBe(
        formatNumber(
          packet.run.duration_ms,
          { maximumFractionDigits: 0 },
          displayLocale,
        ),
      );

      await user.click(
        screen.getByRole("button", {
          name: "pages.runs.report.exportMachine",
        }),
      );
      expect(downloadRunPaperPacketMock).toHaveBeenCalledWith(
        packet.run.run_id,
        rawPacketBytes,
      );
    },
  );

  it("localizes the admitted epoch timestamps while preserving unknown time semantics", () => {
    const timestamp = "2026-08-21T10:00:00Z";
    const epochRef = `sha256:${"a".repeat(64)}`;
    useEpochStalenessMock.mockReturnValue({
      data: {
        projection: {
          current_epoch_ref: epochRef,
          decision_validity_status: "active",
          owner_as_of: timestamp,
          owner_time_reason: null,
          projection_semantic_hash: epochRef,
          revalidation_required: false,
          scoped_epoch_refs: [epochRef],
          status: "stale",
          temporal_scope: { tx_at: timestamp, valid_at: timestamp },
        },
      },
    });
    useRunPaperMock.mockReturnValue({
      data: {
        packet: runPaperPacketFixture(),
        rawPacketBytes: new TextEncoder().encode("{}"),
      },
      isError: false,
      isLoading: false,
    });

    renderReport(undefined, "uk");

    const timeSemantics = screen.getByTestId("run-paper-time-semantics");
    const expected = formatDate(timestamp, "uk", {
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
      month: "short",
      second: "2-digit",
      timeZone: "UTC",
      timeZoneName: "short",
      year: "numeric",
    });
    for (const field of ["valid-at", "tx-at", "payload-as-of", "as-of"]) {
      const temporalField = within(timeSemantics).getByTestId(
        `time-semantics-${field}`,
      );
      expect(within(temporalField).getByRole("definition")).toHaveTextContent(
        expected,
      );
    }
  });

  it("renders same-blob run-paper profiles as separate selected links", () => {
    const packet = runPaperPacketFixture();
    const original = packet.artifact_links[0];
    if (!original) {
      throw new Error("Fixture must carry a run-paper artifact link");
    }
    const firstProfile = `sha256:${"a".repeat(64)}`;
    const secondProfile = `sha256:${"b".repeat(64)}`;
    const selectedLink = (profile: string) => ({
      artifact_ref: {
        ...original.artifact_ref,
        manifest_profile_sha256: profile,
      },
      href: `/api/v1/artifacts/${original.artifact_ref.artifact_id}?${new URLSearchParams(
        { manifest_profile_sha256: profile },
      ).toString()}`,
      relation: "run_output" as const,
    });
    packet.artifact_links = [
      selectedLink(firstProfile),
      selectedLink(secondProfile),
    ];
    useRunPaperMock.mockReturnValue({
      data: {
        packet,
        rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
      },
      isError: false,
      isLoading: false,
    });

    renderReport();

    const firstLink = packet.artifact_links[0];
    const secondLink = packet.artifact_links[1];
    if (!firstLink || !secondLink) {
      throw new Error("Fixture must carry both selected profile links");
    }
    const firstKey = evidenceArtifactRefKey(firstLink.artifact_ref);
    const secondKey = evidenceArtifactRefKey(secondLink.artifact_ref);
    const expectedProfileByRefKey = new Map([
      [firstKey, firstProfile],
      [secondKey, secondProfile],
    ]);
    const expectedLinkByRefKey = new Map([
      [firstKey, firstLink],
      [secondKey, secondLink],
    ]);
    const artifactRows = within(
      screen.getByTestId("run-paper-document"),
    ).getAllByRole("listitem");
    const renderedProfileRefKeys = artifactRows.flatMap((row) =>
      within(row)
        .queryAllByRole("link")
        .map((link) => link.getAttribute("data-run-paper-artifact-ref-key"))
        .filter((refKey): refKey is string => refKey !== null),
    );
    expect([...renderedProfileRefKeys].sort()).toEqual(
      [firstKey, secondKey].sort(),
    );

    for (const [refKey, expectedProfile] of expectedProfileByRefKey) {
      const expectedLink = expectedLinkByRefKey.get(refKey);
      if (!expectedLink) {
        throw new Error(
          "Fixture must bind each profile key to its source link",
        );
      }
      const matchingRows = artifactRows.flatMap((row) =>
        within(row)
          .queryAllByRole("link")
          .filter(
            (link) =>
              link.getAttribute("data-run-paper-artifact-ref-key") === refKey,
          )
          .map((link) => ({ link, row })),
      );
      expect(matchingRows).toHaveLength(1);
      const selectedRow = matchingRows[0];
      if (!selectedRow) {
        throw new Error("Each selected profile key must resolve to one row");
      }
      const rowProfileLinks = within(selectedRow.row)
        .queryAllByRole("link")
        .filter((link) => link.hasAttribute("data-run-paper-artifact-ref-key"));
      expect(rowProfileLinks).toHaveLength(1);
      expect(rowProfileLinks[0]).toBe(selectedRow.link);
      expect(selectedRow.link).toHaveAttribute("href", expectedLink.href);
      expect(
        within(selectedRow.row).getAllByText(new RegExp(expectedProfile, "u")),
      ).toHaveLength(1);
    }
  });

  it("renders the bound record and each authority-abstaining nonreceipt", () => {
    const packet = authorityAbstainingRunPaperPacketFixture();
    useRunPaperMock.mockReturnValue({
      data: {
        packet,
        rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
      },
      isError: false,
      isLoading: false,
    });

    renderReport();

    const abstaining = screen.getByTestId(
      "run-paper-case-authority-abstaining",
    );
    for (const value of [
      "case.fixture",
      "binding.fixture",
      "case.design.fixture",
      "run-1",
      "tenant-a",
      "cell-a",
      "abstained",
      `sha256:${"c".repeat(64)}`,
      `sha256:${"9".repeat(64)}`,
      "generation_cycle_grounding_authority",
      "hypothesis_ledger_admission_authority",
      "layer3_g4_promotion_authority",
      "polisyos.runtime.quality.generation_cycle.GroundingStatus",
      "polisyos.runtime.quality.hypothesis_ledger.HypothesisAdmissionState",
      "polisyos.runtime.quality.proving_ground.governed_promotion_gate.Layer3G4PromotionRecord.promotion_state",
      "grounding_state",
      "grounded_case_projection",
      "admission_state",
      "admitted_case_projection",
      "promotion_state",
      "governed_case_projection",
      "available_run_paper_case",
      "not_established",
      "absent/unallocated",
    ]) {
      expect(abstaining).toHaveTextContent(value);
    }
  });
});
