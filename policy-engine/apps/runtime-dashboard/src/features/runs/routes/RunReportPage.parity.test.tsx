/* eslint-disable testing-library/no-node-access */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { presentRunPaper } from "@/features/runs/domain/runPaperPresentation";
import { buildRunPaperStatusProjection } from "@/features/runs/domain/runPaperStatusProjection";
import { decodeRunPaperDom } from "@/test/runPaperDomTwin";
import { formatDate } from "@/shared/i18n/formatters/date";
import {
  availableRunPaperCaseFixture,
  runPaperBasisBindingFixture,
  runPaperPacketFixture,
} from "@/test/fixtures/runPaper";
import { candidateCapacityPacketFixture } from "@/test/fixtures/candidateCapacity";

const { locale, useAuthzDecisionMock, useRunDetailsMock, useRunPaperMock } =
  vi.hoisted(() => ({
    locale: { value: "en" as "en" | "uk" },
    useAuthzDecisionMock: vi.fn(),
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

vi.mock("@/shared/i18n/LocaleProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/i18n/LocaleProvider")>()),
  useI18n: () => ({
    label: (_map: string, value: string) => value,
    locale: locale.value,
    t: (key: string) => key,
  }),
}));

import RunReportPage from "./RunReportPage";

function renderPacket(
  packet = runPaperPacketFixture(),
  displayLocale: "en" | "uk" = "en",
) {
  locale.value = displayLocale;
  useAuthzDecisionMock.mockReturnValue({
    can: (permission: string) => permission === "runs.review",
    kind: "verified",
  });
  useRunPaperMock.mockReturnValue({
    data: {
      packet,
      rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
    },
    isError: false,
    isLoading: false,
  });
  useRunDetailsMock.mockReturnValue({
    data: { run: { run_id: packet.run.run_id, source_kind: "core_run" } },
    isError: false,
    isLoading: false,
  });
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/runs/run-1/report"]}>
        <Routes>
          <Route path="/runs/:runId/report" element={<RunReportPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function required(container: HTMLElement, selector: string): HTMLElement {
  const element = container.querySelector(selector);
  if (!(element instanceof HTMLElement)) {
    throw new Error(`Missing run paper test region: ${selector}`);
  }
  return element;
}

describe("RunReportPage MACHINE/rendered-DOM parity", () => {
  beforeEach(() => {
    useAuthzDecisionMock.mockReset();
    useRunDetailsMock.mockReset();
    useRunPaperMock.mockReset();
  });

  it.each([
    {
      name: "typed unavailable case",
      packet: runPaperPacketFixture(),
    },
    {
      name: "candidate capacity case",
      packet: candidateCapacityPacketFixture(),
    },
    {
      name: "available case with every issue kind",
      packet: runPaperPacketFixture({
        case_record: availableRunPaperCaseFixture(),
      }),
    },
  ])(
    "decodes the complete $name DOM to the packet presentation",
    ({ packet }) => {
      const { container } = renderPacket(packet);
      expect(screen.getByTestId("run-paper-document")).toBeInTheDocument();
      expect(decodeRunPaperDom(container)).toEqual(presentRunPaper(packet));
    },
  );

  it.each(["current", "limited"] as const)(
    "renders the %s basis binding as nonauthorizing linkage",
    (status) => {
      const packet = runPaperPacketFixture({
        basis_binding: runPaperBasisBindingFixture(status),
      });
      const { container } = renderPacket(packet);
      const authorityNode = required(
        container,
        '[data-run-paper-path="/basisBinding/may_authorize"]',
      );

      expect(decodeRunPaperDom(container)).toEqual(presentRunPaper(packet));
      expect(
        required(
          container,
          '[data-run-paper-path="/basisBinding/binding_status"]',
        ),
      ).toHaveTextContent(status);
      expect(authorityNode).toHaveTextContent("false");
    },
  );

  it("keeps status and reference facts identical across language views", () => {
    const packet = runPaperPacketFixture({
      basis_binding: runPaperBasisBindingFixture("limited"),
      case_record: availableRunPaperCaseFixture(),
    });
    const projection = buildRunPaperStatusProjection(packet);
    const factsIn = () =>
      screen
        .getAllByTestId("run-paper-status-fact")
        .map((element) =>
          JSON.parse(
            element.getAttribute("data-run-paper-status-value") ?? "null",
          ),
        );

    const english = renderPacket(packet, "en");
    const labelAt = (root: HTMLElement) =>
      required(root, '[data-run-paper-status-identity="run_id"] dt')
        .textContent;
    expect(labelAt(english.container)).toBe(
      "pages.runs.report.paper.fields.run",
    );
    const englishFacts = factsIn();
    english.unmount();
    const ukrainian = renderPacket(packet, "uk");
    expect(labelAt(ukrainian.container)).toBe(
      "pages.runs.report.paper.fields.run",
    );
    const ukrainianFacts = factsIn();

    expect(englishFacts).toEqual(projection.facts);
    expect(ukrainianFacts).toEqual(englishFacts);
    expect(
      required(
        ukrainian.container,
        '[data-run-paper-status-identity="intended_audiences"]',
      ),
    ).toHaveTextContent("reviewer, expert");
  });

  it.each(["en", "uk"] as const)(
    "localizes typed report dates and duration for %s while retaining exact raw facts",
    (displayLocale) => {
      const packet = runPaperPacketFixture({
        case_record: availableRunPaperCaseFixture(),
      });
      const { container } = renderPacket(packet, displayLocale);
      const documentRoot = screen.getByTestId("run-paper-document");
      const semanticRoster = required(
        container,
        "[data-run-paper-semantic-roster]",
      );
      expect(documentRoot).toHaveAttribute(
        "data-run-paper-display-locale",
        displayLocale,
      );

      const startedNode = required(
        semanticRoster,
        '[data-run-paper-path="/run/started_at"]',
      );
      const startedRaw = JSON.parse(
        startedNode.getAttribute("data-run-paper-raw") ?? "null",
      ) as { value: string };
      expect(startedRaw.value).toBe(packet.run.started_at);
      expect(startedNode.querySelector("dd")?.textContent).toBe(
        formatDate(packet.run.started_at, displayLocale, {
          day: "numeric",
          hour: "numeric",
          minute: "2-digit",
          month: "short",
          second: "2-digit",
          timeZone: "UTC",
          timeZoneName: "short",
          year: "numeric",
        }),
      );
      expect(startedNode.querySelector("dd")?.textContent).not.toBe(
        packet.run.started_at,
      );

      const finishedNode = required(
        semanticRoster,
        '[data-run-paper-path="/run/finished_at"]',
      );
      expect(finishedNode.querySelector("dd")?.textContent).toBe(
        formatDate(packet.run.finished_at, displayLocale, {
          day: "numeric",
          hour: "numeric",
          minute: "2-digit",
          month: "short",
          second: "2-digit",
          timeZone: "UTC",
          timeZoneName: "short",
          year: "numeric",
        }),
      );

      const caseAsOfNode = required(
        semanticRoster,
        '[data-run-paper-path="/caseRecord/blockers/0/source_bindings/0/as_of"]',
      );
      expect(caseAsOfNode.querySelector("dd")?.textContent).toBe(
        formatDate(
          availableRunPaperCaseFixture().blockers[0]?.source_bindings[0]?.as_of,
          displayLocale,
          {
            day: "numeric",
            hour: "numeric",
            minute: "2-digit",
            month: "short",
            second: "2-digit",
            timeZone: "UTC",
            timeZoneName: "short",
            year: "numeric",
          },
        ),
      );

      const durationNode = required(
        semanticRoster,
        '[data-run-paper-path="/run/duration_ms"]',
      );
      expect(durationNode.getAttribute("data-run-paper-raw")).toBe(
        JSON.stringify({
          kind: "number",
          path: "/run/duration_ms",
          value: packet.run.duration_ms,
        }),
      );
      expect(durationNode.querySelector("dd")?.textContent).toBe(
        new Intl.NumberFormat(displayLocale === "en" ? "en-US" : "uk-UA", {
          maximumFractionDigits: 0,
        }).format(packet.run.duration_ms ?? 0),
      );
      expect(decodeRunPaperDom(container)).toEqual(presentRunPaper(packet));
    },
  );

  it("keeps missing and invalid typed presentation values honest", () => {
    const packet = runPaperPacketFixture();
    Reflect.set(packet.run, "started_at", "not-a-date");
    Reflect.set(packet.run, "finished_at", null);
    Reflect.set(packet.run, "duration_ms", 0);
    const { container } = renderPacket(packet, "uk");
    const documentRoot = screen.getByTestId("run-paper-document");

    expect(
      required(documentRoot, '[data-run-paper-field="run.started_at"]'),
    ).toHaveTextContent("not-a-date");
    expect(
      documentRoot.querySelector('[data-run-paper-field="run.finished_at"]'),
    ).not.toBeInTheDocument();
    expect(
      required(documentRoot, '[data-run-paper-field="run.duration_ms"]'),
    ).toHaveTextContent("0");
    expect(
      required(
        container,
        '[data-run-paper-path="/run/finished_at"]',
      ).getAttribute("data-run-paper-raw"),
    ).toBe(JSON.stringify({ kind: "null", path: "/run/finished_at" }));
    expect(decodeRunPaperDom(container)).toEqual(presentRunPaper(packet));
  });

  it("omits null timestamp and duration facts while retaining null raw values", () => {
    const packet = runPaperPacketFixture();
    Reflect.set(packet.run, "started_at", null);
    Reflect.set(packet.run, "finished_at", null);
    Reflect.set(packet.run, "duration_ms", null);
    const { container } = renderPacket(packet, "uk");
    const documentRoot = screen.getByTestId("run-paper-document");

    for (const field of [
      "run.started_at",
      "run.finished_at",
      "run.duration_ms",
    ]) {
      expect(
        documentRoot.querySelector(`[data-run-paper-field="${field}"]`),
      ).not.toBeInTheDocument();
      expect(
        required(
          container,
          `[data-run-paper-path="/${field.replace(".", "/")}"]`,
        ).getAttribute("data-run-paper-raw"),
      ).toBe(
        JSON.stringify({
          kind: "null",
          path: `/${field.replace(".", "/")}`,
        }),
      );
    }
    expect(decodeRunPaperDom(container)).toEqual(presentRunPaper(packet));
  });

  it("rejects raw typed-value changes behind a localized rendered value", () => {
    const packet = runPaperPacketFixture();
    const { container } = renderPacket(packet, "uk");
    const startedNode = required(
      container,
      '[data-run-paper-path="/run/started_at"]',
    );
    expect(decodeRunPaperDom(container)).toEqual(presentRunPaper(packet));

    startedNode.setAttribute(
      "data-run-paper-raw",
      JSON.stringify({
        kind: "string",
        path: "/run/started_at",
        value: "2026-08-22T10:00:00Z",
      }),
    );

    expect(() => decodeRunPaperDom(container)).toThrow(
      "Run paper semantic raw fact does not match printed text",
    );
  });

  it("rejects an unrecognized human display locale", () => {
    const packet = runPaperPacketFixture();
    const { container } = renderPacket(packet, "en");
    required(container, "[data-run-paper-document]").setAttribute(
      "data-run-paper-display-locale",
      "fr",
    );

    expect(() => decodeRunPaperDom(container)).toThrow(
      "Run paper display locale is invalid",
    );
  });

  it.each([
    {
      apply: (container: HTMLElement) => {
        required(container, '[data-run-paper-path="/caseRecord"]').remove();
      },
      name: "removed fact",
    },
    {
      apply: (container: HTMLElement) => {
        const node = required(
          container,
          '[data-run-paper-path="/caseRecord/design_record/record_id"]',
        );
        node.parentElement?.append(node.cloneNode(true));
      },
      name: "duplicate fact",
    },
    {
      apply: (container: HTMLElement) => {
        const node = required(
          container,
          '[data-run-paper-path="/caseRecord/design_record/record_id"]',
        );
        node.setAttribute(
          "data-run-paper-raw",
          JSON.stringify({
            kind: "string",
            path: "/caseRecord/design_record/record_id",
            value: "Недоступно",
          }),
        );
      },
      name: "localized authority fact",
    },
    {
      apply: (container: HTMLElement) => {
        const anchor = document.createElement("a");
        anchor.href = "/api/v1/artifacts/synthetic";
        anchor.textContent = "synthetic";
        required(container, "[data-run-paper-document]").append(anchor);
      },
      name: "synthetic link",
    },
  ])("rejects a rendered $name mutation", ({ apply }) => {
    const packet = runPaperPacketFixture({
      case_record: availableRunPaperCaseFixture(),
    });
    const { container } = renderPacket(packet);
    expect(decodeRunPaperDom(container)).toEqual(presentRunPaper(packet));

    apply(container);

    expect(() => decodeRunPaperDom(container)).toThrow();
  });

  it("requires an empty admitted-link roster to render zero anchors", () => {
    const packet = runPaperPacketFixture({ artifact_links: [] });
    const { container } = renderPacket(packet);
    expect(decodeRunPaperDom(container)).toEqual(presentRunPaper(packet));
    expect(
      screen.getByTestId("run-paper-document").querySelectorAll("a[href]"),
    ).toHaveLength(0);
  });
});
