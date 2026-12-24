import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterAll, vi } from "vitest";

import { useRunAgents } from "@/api/hooks/useRunAgents";
import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { server } from "@/test/msw/server";
import { renderWithProviders, waitForObservedAuthMe } from "@/test/render";

import AgentPipelinePanel from "./AgentPipelinePanel";

vi.hoisted(() => {
  vi.stubEnv("VITE_RUNTIME_API_URL", "http://localhost");
});
afterAll(() => vi.unstubAllEnvs());

const runId = "run-1";

function SelectedAgentPipeline() {
  const { data, error } = useRunAgents(runId);
  if (error) {
    throw error;
  }
  return data ? <AgentPipelinePanel payload={data.pipeline} /> : null;
}

const measuredZero = {
  budget_ms: 100,
  duration_ms: 0,
  measured_sample_count: 1,
  phase: "retrieval.materialize",
  sample_count: 1,
  status: "within_budget",
};

async function mountPipeline(fields: Record<string, unknown>): Promise<void> {
  server.use(
    http.get(`*/api/v1/runs/${runId}/agents`, () =>
      HttpResponse.json({
        meta: {
          request_id: "agent-timing",
          generated_at: "2026-12-02T00:00:00Z",
        },
        pipeline: {
          run_id: runId,
          source_kind: "core_run",
          total_attempts: 1,
          attempts: [{ attempt: 1 }],
          ...fields,
        },
      }),
    ),
  );
  const { queryClient } = renderWithProviders(
    <WorkspaceBoundary workspaceKey="runsDecisions">
      <SelectedAgentPipeline />
    </WorkspaceBoundary>,
    { initialEntries: [`/runs/${runId}/agents`] },
  );
  await waitForObservedAuthMe(queryClient);
  await screen.findByText("Attempts", { exact: true });
}

async function mountBudget(
  performanceSummary: Record<string, unknown>,
): Promise<void> {
  await mountPipeline({ performance_summary: performanceSummary });
  await screen.findByRole("heading", { name: "Performance budget" });
}

describe("AgentPipelinePanel phase budget", () => {
  beforeEach(() => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
  });

  afterEach(() => {
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  });

  it.each([
    { name: "omitted rows", summary: {} },
    { name: "empty rows", summary: { phase_budgets: [] } },
    {
      name: "a legacy synthetic zero",
      summary: {
        phase_budgets: [
          {
            budget_ms: 100,
            duration_ms: 0,
            phase: "llm.total",
            status: "within_budget",
          },
        ],
      },
    },
    {
      name: "a measured phase and a partly measured phase",
      summary: {
        phase_budgets: [
          measuredZero,
          {
            budget_ms: 100,
            measured_sample_count: 1,
            phase: "llm.total",
            sample_count: 2,
            status: "unknown",
          },
        ],
      },
    },
  ])("withholds a green status for $name", async ({ summary }) => {
    await mountBudget(summary);

    expect(screen.queryByText("Within budget")).not.toBeInTheDocument();
    const budget = screen.getByRole("region", { name: "Performance budget" });
    const status = within(budget).getByText("Unknown");
    expect(status).toBeVisible();
    expect(status).toHaveClass("text-muted");
  });

  it("shows an actual measured zero within an established budget", async () => {
    await mountBudget({ phase_budgets: [measuredZero] });

    const budget = screen.getByRole("region", { name: "Performance budget" });
    const status = within(budget).getByText("Within budget");
    expect(status).toBeVisible();
    expect(status).toHaveClass("text-[var(--color-status-approved)]");
    expect(within(budget).getByText("0 ms")).toBeVisible();
  });

  it.each([
    {
      name: "a measured overage",
      overage: {
        ...measuredZero,
        duration_ms: 120,
        status: "over_budget",
      },
    },
    {
      name: "a partly measured overage",
      overage: {
        budget_ms: 100,
        measured_sample_count: 1,
        phase: "retrieval.materialize",
        sample_count: 2,
        status: "over_budget",
      },
    },
    {
      name: "a recorded legacy overage",
      overage: {
        budget_ms: 100,
        duration_ms: 120,
        phase: "retrieval.materialize",
        status: "over_budget",
      },
    },
  ])("keeps $name visible beside missing observations", async ({ overage }) => {
    await mountBudget({
      phase_budgets: [
        overage,
        {
          budget_ms: 100,
          measured_sample_count: 0,
          phase: "llm.total",
          sample_count: 1,
          status: "unknown",
        },
      ],
    });

    const budget = screen.getByRole("region", { name: "Performance budget" });
    const status = within(budget).getByText("1 over budget");
    expect(status).toBeVisible();
    expect(status).toHaveClass("text-[var(--color-status-pending)]");
    expect(within(budget).queryByText("Within budget")).not.toBeInTheDocument();
  });

  it.each([
    {
      name: "a partly measured phase",
      row: { measured_sample_count: 1, sample_count: 2 },
    },
    {
      name: "a different complete phase total",
      row: { duration_ms: 192, measured_sample_count: 2, sample_count: 2 },
    },
  ])("withholds the LLM total with $name", async ({ row }) => {
    await mountBudget({
      llm: { latency_ms: 140 },
      phase_budgets: [{ phase: "llm.total", ...row }],
    });

    expect(screen.queryByText("140 ms")).not.toBeInTheDocument();
  });

  it("keeps a complete measured LLM total of zero", async () => {
    await mountBudget({
      llm: { latency_ms: 0 },
      phase_budgets: [{ ...measuredZero, phase: "llm.total" }],
    });

    const budget = screen.getByRole("region", { name: "Performance budget" });
    expect(within(budget).getByText("Cumulative variant time")).toBeVisible();
    expect(within(budget).getAllByText("0 ms")).toHaveLength(2);
  });
});

describe("AgentPipelinePanel owner verdict labels", () => {
  beforeEach(() => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
  });

  afterEach(() => {
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  });

  it("shows warn as a caution label while retaining the raw owner verdict", async () => {
    await mountPipeline({ latest_verdict: "warn" });

    const verdict = screen.getByText("Warning recorded");
    expect(verdict).toHaveAttribute("data-owner-verdict-diagnostic", "warn");
    expect(verdict).toHaveAttribute("data-owner-verdict-caution", "true");
    expect(
      screen.queryByText(/approved|passed|publishable/i, { selector: "p" }),
    ).not.toBeInTheDocument();
    expect(verdict).not.toHaveTextContent(/approved|passed|publishable/i);
  });

  it("does not normalize a padded warning into the registered caution label", async () => {
    await mountPipeline({ latest_verdict: " warn " });

    expect(screen.queryByText("Warning recorded")).not.toBeInTheDocument();
    const status = screen.getByText(
      (_content, element) =>
        element?.getAttribute("data-owner-verdict-diagnostic") === " warn ",
    );
    expect(status).not.toHaveAttribute("data-owner-verdict-caution");
  });
});

describe("AgentPipelinePanel observed timing", () => {
  beforeEach(() => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
  });

  afterEach(() => {
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  });

  it("honors the selected retrieval observation over the legacy duration", async () => {
    await mountPipeline({
      retrieval: {
        phases: [
          { phase: "reported-zero", duration_ms: 40, observed_duration_ms: 0 },
          {
            phase: "explicit-null",
            duration_ms: 75,
            observed_duration_ms: null,
          },
          { phase: "legacy-zero", duration_ms: 0 },
          { phase: "legacy-positive", duration_ms: 12 },
          { phase: "missing" },
        ],
      },
    });
    expect(screen.getByText("reported-zero")).toBeVisible();
    expect(screen.queryByText("40 ms")).not.toBeInTheDocument();
    expect(screen.queryByText("75 ms")).not.toBeInTheDocument();
    expect(screen.getByText("0 ms")).toBeVisible();
    expect(screen.getByText("12 ms")).toBeVisible();
  });

  it("withholds an incomplete model total while preserving a selected zero step", async () => {
    const user = userEvent.setup();
    await mountPipeline({
      attempts: [
        {
          attempt: 1,
          steps: [
            {
              agent: "executor",
              action: "measure_zero",
              latency_ms: 0,
              observed_duration_ms: 17,
              provider_latency_ms: 0,
              model_variant_id: "complete",
            },
            {
              agent: "executor",
              action: "measure_positive",
              latency_ms: 120,
              observed_duration_ms: 170,
              provider_latency_ms: 120,
              model_variant_id: "complete",
            },
            {
              agent: "executor",
              action: "partial_positive",
              latency_ms: 60,
              provider_latency_ms: 60,
              model_variant_id: "partial",
            },
            {
              agent: "executor",
              action: "partial_unknown",
              latency_ms: 99,
              observed_duration_ms: 35,
              provider_latency_ms: null,
              model_variant_id: "partial",
            },
            {
              agent: "executor",
              action: "recorded_only",
              latency_ms: 91,
              model_variant_id: "legacy",
            },
            {
              agent: "executor",
              action: "reopened_history",
              latency_ms: 92,
              observed_duration_ms: null,
              provider_latency_ms: null,
              model_variant_id: "legacy",
            },
          ],
        },
      ],
    });
    const partial = screen.getByRole("group", { name: "Variant: partial" });
    expect(within(partial).queryByText("60 ms")).not.toBeInTheDocument();
    const complete = screen.getByRole("group", { name: "Variant: complete" });
    expect(within(complete).getByText("Provider latency")).toBeVisible();
    expect(within(complete).getByText("120 ms")).toBeVisible();
    const legacy = screen.getByRole("group", { name: "Variant: legacy" });
    expect(within(legacy).queryByText("91 ms")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /measure zero/i }));

    expect(screen.getByText("Observed step duration")).toBeVisible();
    expect(screen.getByText("17 ms")).toBeVisible();
    expect(screen.getByText("0 ms")).toBeVisible();
    expect(screen.queryByText("Recorded latency")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /partial unknown/i }));

    expect(screen.getByText("35 ms")).toBeVisible();
    expect(screen.queryByText("99 ms")).not.toBeInTheDocument();
    expect(screen.queryByText("Recorded latency")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /recorded only/i }));

    expect(screen.getByText("Recorded latency")).toBeVisible();
    expect(screen.getByText("91 ms")).toBeVisible();

    await user.click(screen.getByRole("button", { name: /reopened history/i }));

    expect(screen.getByText("Recorded latency")).toBeVisible();
    expect(screen.getByText("92 ms")).toBeVisible();
  });

  it("shows a zero span only when two activity observations are present", async () => {
    const timestamp = "2026-12-02T00:00:00Z";
    const step = { agent: "executor", action: "first_observation", timestamp };
    const attempt = {
      started_at: timestamp,
      finished_at: timestamp,
      duration_ms: 0,
    };
    await mountPipeline({
      attempts: [
        { attempt: 1, ...attempt, steps: [step] },
        {
          attempt: 2,
          ...attempt,
          steps: [step, { ...step, action: "second_observation" }],
        },
      ],
    });

    expect(screen.getAllByText(/observed activity span/i)).toHaveLength(2);
    expect(screen.getByText(/observed activity span.*unknown/i)).toBeVisible();
    expect(screen.getByText(/observed activity span.*0 ms/i)).toBeVisible();
  });
});
