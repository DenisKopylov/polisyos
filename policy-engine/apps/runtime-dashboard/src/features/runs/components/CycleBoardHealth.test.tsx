import { QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";

import { TelemetryProvider } from "@/app/providers/TelemetryProvider";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import { server } from "@/test/msw/server";
import { createTestQueryClient } from "@/test/queryClient";

import CycleBoardPage from "../routes/CycleBoardPage";

vi.mock("@/app/authz/AuthzProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/app/authz/AuthzProvider")>()),
  useAuthzDecision: () => ({
    kind: "verified",
    can: (action: string) => action === "runs.review",
  }),
}));

vi.mock("@/features/runs/api/useDepthNCycleBoardProjection", () => ({
  useDepthNCycleBoardProjection: () => ({ isLoading: true }),
}));

vi.mock("@/features/runs/api/useConfidenceLedgerRiskSpend", () => ({
  useConfidenceLedgerRiskSpend: () => ({ isLoading: true }),
}));

const endpoint = "*/api/v1/exports/governed-projections/cycle-board-health";
const sourceRef =
  "sha256:8f50a2f32728c743f8675dd3408fbdffccf35f26ff09347c0f327cee954afdc0";
const measuredWindowStart = "2026-12-04T10:15:00Z";
const measuredWindowEnd = "2026-12-04T11:15:00Z";
const healthProjectionHash = `sha256:${"b".repeat(64)}`;

const missingSignal = {
  owner: "team-runtime-quality",
  status: "not_established",
  value: null,
  numerator: null,
  denominator: null,
  window_start: null,
  window_end: null,
  source_refs: [],
  uncertainty: "not_established",
  reason: "campaign_measurement_not_established",
} as const;

const measuredSearch = {
  metric_id: "search-recall@known-seeds+index-staleness",
  owner: "team-runtime-quality",
  status: "reported",
  value: 1,
  numerator: 1,
  denominator: 1,
  window_start: measuredWindowStart,
  window_end: measuredWindowEnd,
  source_refs: [sourceRef],
  uncertainty: "bounded_seed_probe_not_campaign",
  reason: "g1_probe_scope_only",
} as const;

const healthPacket = {
  schema_version: "policyos.runtime.cycle_board_health.v1",
  projection_rule_version: "policyos.runtime.cycle_board_health.v1",
  source_dependency_hash: `sha256:${"a".repeat(64)}`,
  projection_hash: healthProjectionHash,
  replay_address: `/api/v1/exports/governed-projections/cycle-board-health?export_projection_hash=${encodeURIComponent(healthProjectionHash)}`,
  status: "not_established",
  campaign: null,
  observation_scope: "operator_global_stored_g1_probe",
  source_verification: "not_established",
  current_index_freshness: "not_established",
  authoritative_for: ["stored_g1_report_readout"],
  may_not_use_for: [
    "campaign_qualification",
    "source_verification",
    "current_index_freshness",
    "search_ceiling",
    "domain_ceiling",
    "causal_interpretation",
    "closeout_authority",
    "publication_authority",
  ],
  signals: [
    { ...missingSignal, metric_id: "envelope-expansion-rate" },
    { ...missingSignal, metric_id: "adapter-semantic-loss" },
    {
      ...missingSignal,
      metric_id: "governance-throughput",
      owner: "principal-governance",
    },
    { ...missingSignal, metric_id: "demand-pull-vs-abstention" },
    measuredSearch,
  ],
  search_ceiling: "not_established",
  causal_interpretation: "not_established",
} as const;

function renderReviewerPage() {
  const queryClient = createTestQueryClient();
  render(
    <QueryClientProvider client={queryClient}>
      <LocaleProvider>
        <TelemetryProvider>
          <CycleBoardPage />
        </TelemetryProvider>
      </LocaleProvider>
    </QueryClientProvider>,
  );
  return queryClient;
}

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "en");
});

afterEach(() => {
  localStorage.removeItem(LOCALE_STORAGE_KEY);
});

it("reads the five signals on the reviewer page and keeps missing measurements distinct from a measured 1 / 1", async () => {
  server.use(http.get(endpoint, () => HttpResponse.json(healthPacket)));

  renderReviewerPage();

  const panel = await screen.findByRole("region", { name: "System health" });
  const metrics = await within(panel).findByRole("table");
  expect(within(metrics).getAllByRole("row")).toHaveLength(6);

  const missing = within(metrics).getByRole("row", {
    name: /governance throughput/i,
  });
  expect(missing).toHaveTextContent("Not established");
  expect(missing).toHaveTextContent("principal-governance");
  expect(missing).toHaveTextContent(
    "Measurement is unavailable for the bound campaign",
  );
  expect(missing).not.toHaveTextContent(/\b0\b/);

  const measured = within(metrics).getByRole("row", {
    name: /known-seed search recall/i,
  });
  expect(measured).toHaveTextContent("1 / 1");
  expect(measured).toHaveTextContent(measuredWindowStart);
  expect(measured).toHaveTextContent(measuredWindowEnd);
  expect(measured).toHaveTextContent(sourceRef);
  expect(measured).toHaveTextContent("Limited known-seed set");
  expect(measured).toHaveTextContent("link to the current campaign is unknown");
  expect(measured).toHaveTextContent("Source verification not established.");
  expect(measured).toHaveTextContent(
    "Stored report. Source verification not established.",
  );
  expect(panel).toHaveTextContent("Ceiling not established");
  expect(panel).toHaveTextContent(
    "This readout covers the deployment. Independent source verification and current index freshness are not established.",
  );
  expect(panel).toHaveTextContent("Causal effect not established");
});

it.each([
  [
    "a packet with no declared authority bounds",
    {
      ...healthPacket,
      authoritative_for: undefined,
      may_not_use_for: undefined,
    },
  ],
  [
    "an authority grant for campaign qualification",
    { ...healthPacket, authoritative_for: ["campaign_qualification"] },
  ],
  [
    "a packet with a removed use prohibition",
    { ...healthPacket, may_not_use_for: healthPacket.may_not_use_for.slice(1) },
  ],
  [
    "a missing signal carrying a numeric value",
    {
      ...healthPacket,
      signals: healthPacket.signals.map((signal) =>
        signal.metric_id === "governance-throughput"
          ? { ...signal, value: 0 }
          : signal,
      ),
    },
  ],
  [
    "a domain ceiling outside the current projection contract",
    { ...healthPacket, search_ceiling: "domain_ceiling_candidate" },
  ],
  [
    "a source verification claim outside the current projection contract",
    { ...healthPacket, source_verification: "verified" },
  ],
  [
    "a campaign assignment on the operator-global G1 readout",
    {
      ...healthPacket,
      campaign: {
        profile: "review",
        case_id: "other-case",
        edition: "other-edition",
      },
    },
  ],
  [
    "an available claim without campaign evidence",
    { ...healthPacket, status: "available" },
  ],
  [
    "a numeric observation for an unmeasured G8 owner",
    {
      ...healthPacket,
      signals: healthPacket.signals.map((signal) =>
        signal.metric_id === "governance-throughput"
          ? {
              ...measuredSearch,
              metric_id: signal.metric_id,
              owner: signal.owner,
            }
          : signal,
      ),
    },
  ],
  [
    "a substitute for one of the five canonical G8 metrics",
    {
      ...healthPacket,
      signals: healthPacket.signals.map((signal) =>
        signal.metric_id === "adapter-semantic-loss"
          ? { ...signal, metric_id: "other-semantic-loss" }
          : signal,
      ),
    },
  ],
  [
    "a recall value inconsistent with its known-seed counts",
    {
      ...healthPacket,
      signals: healthPacket.signals.map((signal) =>
        signal.metric_id === measuredSearch.metric_id
          ? { ...signal, value: 0 }
          : signal,
      ),
    },
  ],
])("refuses %s at the transport boundary", async (_label, packet) => {
  server.use(http.get(endpoint, () => HttpResponse.json(packet)));

  renderReviewerPage();

  expect(await screen.findByText("System health unavailable")).toBeVisible();
  expect(screen.queryByRole("table")).not.toBeInTheDocument();
});

it("shows a measured zero with the saved G1 scope in Ukrainian", async () => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "uk");
  server.use(
    http.get(endpoint, () =>
      HttpResponse.json({
        ...healthPacket,
        status: "not_established",
        campaign: null,
        signals: healthPacket.signals.map((signal) =>
          signal.metric_id === measuredSearch.metric_id
            ? {
                ...signal,
                value: 0,
                numerator: 0,
                uncertainty: "bounded_seed_probe_not_campaign",
                reason: "g1_probe_miss",
              }
            : { ...signal, reason: "campaign_measurement_not_established" },
        ),
      }),
    ),
  );

  renderReviewerPage();

  const measured = await screen.findByRole("row", {
    name: /повнота пошуку відомих результатів/i,
  });
  expect(within(measured).getByText("0")).toBeVisible();
  expect(within(measured).getByText("0 / 1")).toBeVisible();
  expect(measured).toHaveTextContent(
    "Збережений звіт G1 фіксує, що відомий контрольний приклад не знайдено.",
  );
  expect(measured).toHaveTextContent(
    "Актуальність індексу, джерело й звʼязок із поточною кампанією незалежно не підтверджені.",
  );
  expect(measured).toHaveTextContent(
    "Збережений звіт. Перевірку джерела не встановлено.",
  );
  expect(measured).toHaveTextContent(
    "Невизначеність для кампанії не встановлено",
  );
});

it("hides the preceding measurement during a refresh and after a failed response", async () => {
  server.use(http.get(endpoint, () => HttpResponse.json(healthPacket)));
  const queryClient = renderReviewerPage();
  expect(await screen.findByText("1 / 1")).toBeVisible();

  let failRefresh!: () => void;
  const pendingRefresh = new Promise<void>((resolve) => {
    failRefresh = resolve;
  });
  server.use(
    http.get(endpoint, async () => {
      await pendingRefresh;
      return HttpResponse.json(
        { detail: "Source unavailable" },
        { status: 503 },
      );
    }),
  );

  act(() => {
    void queryClient.invalidateQueries({
      queryKey: ["governed-projection", "cycle-board-health"],
    });
  });
  try {
    expect(
      await screen.findByText("Loading system health"),
    ).toBeInTheDocument();
    expect(screen.queryByText("1 / 1")).not.toBeInTheDocument();
  } finally {
    failRefresh();
  }
  expect(await screen.findByText("System health unavailable")).toBeVisible();
  expect(screen.queryByText("1 / 1")).not.toBeInTheDocument();
});

it.each([
  ["en", /Local rehearsal on fixed inputs/, "Grounded abstention"],
  ["uk", /Локальна репетиція на зафіксованих входах/, "Обґрунтоване утримання"],
])(
  "reads separate native demand outcomes without qualifying the campaign (%s)",
  async (locale, scope, abstention) => {
    localStorage.setItem(LOCALE_STORAGE_KEY, locale);
    const demand = {
      ...measuredSearch,
      metric_id: "demand-pull-vs-abstention",
      value: null,
      numerator: null,
      denominator: null,
      uncertainty: "frozen_local_rehearsal",
      reason: null,
      owner_readings: [
        { reading: "routed", numerator: 2, denominator: 3 },
        { reading: "grounded_result", numerator: 1, denominator: 3 },
        { reading: "grounded_abstention", numerator: 1, denominator: 3 },
        { reading: "unchanged_blocker", numerator: 1, denominator: 3 },
        { reading: "out_of_envelope_abstention", numerator: 0, denominator: 3 },
      ],
    };
    server.use(
      http.get(endpoint, () =>
        HttpResponse.json({
          ...healthPacket,
          schema_version: "policyos.runtime.cycle_board_health.v2",
          projection_rule_version: "policyos.runtime.cycle_board_health.v2",
          observation_scope: "operator_internal_frozen_rehearsal",
          authoritative_for: ["local_owner_history_readout"],
          signals: healthPacket.signals.map((signal) =>
            signal.metric_id === demand.metric_id ? demand : signal,
          ),
        }),
      ),
    );

    renderReviewerPage();
    expect(await screen.findByText(scope)).toBeVisible();
    expect(screen.getByRole("table")).toHaveTextContent("2 / 3");
    expect(screen.getByRole("table")).toHaveTextContent(abstention);
  },
);
