import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { PropsWithChildren } from "react";
import { afterAll, vi } from "vitest";

import { counterfactualMetricsSchema } from "@/api/validators";
import { CounterfactualProvider } from "@/app/providers/CounterfactualProvider";
import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import {
  EpochSemanticsProvider,
  type EpochSemantics,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import metricsFixture from "@/test/contracts/fixtures/counterfactual-metrics.json";
import { server } from "@/test/msw/server";
import { createTestQueryClient } from "@/test/queryClient";

import { ScenarioWorkbench } from "./ScenarioWorkbench";

// The Node Request constructor needs an absolute URL for the in-process handlers.
vi.hoisted(() => {
  vi.stubEnv("VITE_RUNTIME_API_URL", "http://localhost");
});
afterAll(() => vi.unstubAllEnvs());

const runEpochRef = "sha256:" + "a".repeat(64);
const enclosingRunEpoch = {
  asOf: "2033-01-13T09:00:00Z",
  asOfReason: null,
  currentEpochRef: runEpochRef,
  epochRefs: [runEpochRef],
  kind: "admitted",
  projectionSemanticHash: "sha256:" + "b".repeat(64),
  revalidationRequired: false,
  status: "current",
  validityStatus: "valid",
} satisfies EpochSemantics;

const fixture = counterfactualMetricsSchema.parse(metricsFixture);
const foreignRunId = "R_other_scenario_baseline";
const retainedManifestHash = "sha256:" + "d".repeat(64);
const saved = metricsWithManifest({
  ...fixture.scenario,
  lifecycle_status: "saved",
  revision: 2,
  status: "draft",
});
const calculated = metricsWithManifest({
  ...saved.scenario,
  status: "computed",
});
const generated = metricsWithManifest(
  {
    ...fixture.scenario,
    model_family: "runtime-counterfactual-linearized",
    computed_at: "2026-02-11T13:00:00Z",
    manifest_hash: "",
  },
  metricsFixture.metrics.policy_cost.scenario_ref.manifest_hash,
);
const generatedListing = {
  ...generated,
  scenario: {
    ...generated.scenario,
    computed_at: fixture.scenario.computed_at,
    temporal_scope: {
      ...metricsFixture.scenario.temporal_scope,
      scenario_id: null,
    },
  },
};

function metricsWithManifest(
  scenario: typeof fixture.scenario,
  refHash = scenario.manifest_hash,
) {
  const metric = metricsFixture.metrics.policy_cost;
  return counterfactualMetricsSchema.parse({
    ...metricsFixture,
    scenario,
    metrics: {
      policy_cost: {
        ...metric,
        scenario_ref: {
          ...metric.scenario_ref,
          status: scenario.status,
          manifest_hash: refHash,
        },
      },
    },
  });
}

function renderWorkbench(runId: string) {
  const queryClient = createTestQueryClient();
  return render(<ScenarioWorkbench runId={runId} />, {
    wrapper: ({ children }: PropsWithChildren) => (
      <QueryClientProvider client={queryClient}>
        <LocaleProvider>
          <CounterfactualProvider>
            <EpochSemanticsProvider value={enclosingRunEpoch}>
              {children}
            </EpochSemanticsProvider>
          </CounterfactualProvider>
        </LocaleProvider>
      </QueryClientProvider>
    ),
  });
}

function scenarioList(payload: typeof fixture) {
  return {
    meta: payload.meta,
    run_id: payload.run_id,
    temporal_scope: payload.temporal_scope,
    scenarios: [payload.scenario],
  };
}

function scenarioMetrics(runId: string, scenarioId: string) {
  const temporalScope = {
    ...metricsFixture.temporal_scope,
    scenario_id: scenarioId,
  };
  const metric = metricsFixture.metrics.policy_cost;
  return counterfactualMetricsSchema.parse({
    ...metricsFixture,
    run_id: runId,
    temporal_scope: temporalScope,
    scenario: {
      ...metricsFixture.scenario,
      id: scenarioId,
      baseline_run_id: runId,
      policy_question: "What if the next run's cost cap changes?",
      temporal_scope: temporalScope,
    },
    metrics: {
      policy_cost: {
        ...metric,
        counterfactual: { ...metric.counterfactual, time: temporalScope },
        delta: { ...metric.delta, time: temporalScope },
        scenario_ref: {
          ...metric.scenario_ref,
          id: scenarioId,
          baseline_run_id: runId,
          temporal_scope: temporalScope,
        },
      },
    },
  });
}

describe("ScenarioWorkbench", () => {
  it.each([
    ["saved", calculated, calculated],
    ["generated", generated, generatedListing],
  ])(
    "keeps the %s scenario quantities and computation time separate from the run epoch",
    async (_, payload, listing) => {
      const { scenario } = payload;
      const requestedScenarios: Array<string | null> = [];
      server.use(
        http.get("*/api/v1/runs/:runId/scenarios", ({ params }) => {
          if (params.runId !== payload.run_id) {
            return new HttpResponse(null, { status: 404 });
          }
          return HttpResponse.json(scenarioList(listing));
        }),
        http.get("*/api/v1/runs/:runId/metrics", ({ params, request }) => {
          const scenarioId = new URL(request.url).searchParams.get(
            "scenario_id",
          );
          requestedScenarios.push(scenarioId);
          if (params.runId !== payload.run_id || scenarioId !== scenario.id) {
            return new HttpResponse(null, { status: 404 });
          }
          return HttpResponse.json(payload, {
            headers: { "X-Scenario-Scope": scenario.id },
          });
        }),
      );

      renderWorkbench(payload.run_id);

      const chart = await screen.findByRole("figure", {
        name:
          "Policy cost: baseline, scenario and difference chart for " +
          scenario.id,
      });
      expect(screen.getByRole("combobox", { name: "Scenario" })).toHaveValue(
        scenario.id,
      );
      expect(
        screen.queryByText(/sensitivity example.*fixed percentages/i) !== null,
      ).toBe(payload === generated);
      expect(requestedScenarios).toEqual([scenario.id]);
      const intervention = scenario.interventions[0];
      if (!intervention)
        throw new Error(
          "The selected test scenario must have an intervention.",
        );
      const values = screen.getByRole("group", {
        name: intervention.value.label ?? intervention.field,
      });
      expect(
        within(values).getByTestId("baseline-value"),
      ).not.toHaveTextContent(/^0$/u);
      expect(within(values).queryByRole("slider")).not.toBeInTheDocument();
      expect(within(values).queryByRole("spinbutton")).not.toBeInTheDocument();
      expect(
        within(chart).getByTestId("counterfactual-value-actual"),
      ).toHaveTextContent("100");
      expect(
        within(chart).getByTestId("counterfactual-value-scenario"),
      ).toHaveTextContent("95");
      expect(
        within(chart).getByTestId("counterfactual-value-delta"),
      ).toHaveTextContent("-5");

      const manifest = screen.getByRole("region", {
        name: "Scenario manifest",
      });
      const computed = new Intl.DateTimeFormat(undefined, {
        dateStyle: "medium",
        timeStyle: "short",
      }).format(new Date(scenario.computed_at ?? ""));
      expect(
        within(manifest).getByText("Computed", { selector: "dt" }),
      ).toBeVisible();
      expect(within(manifest).getByText(computed)).toBeVisible();

      expect(screen.getByTestId("time-semantics-epoch")).toHaveTextContent(
        "Epoch not established",
      );
      expect(screen.getByTestId("time-semantics-as-of")).toHaveTextContent(
        "Time not established",
      );
      expect(screen.getByTestId("time-semantics-as-of")).toHaveAttribute(
        "data-raw-value",
        "epoch_projection_not_established",
      );
      for (const role of [
        "valid-at",
        "tx-at",
        "payload-as-of",
        "source-as-of",
        "observed-at",
      ]) {
        expect(screen.getByTestId("time-semantics-" + role)).toHaveTextContent(
          "unknown",
        );
      }
    },
  );

  it("reads the new run's listed scenario when the provider still holds the previous run's selection", async () => {
    const initialDefault = scenarioMetrics(fixture.run_id, "scn_first_default");
    const selected = scenarioMetrics(foreignRunId, "scn_next_run");
    const requestedForNextRun: Array<string | null> = [];
    server.use(
      http.get("*/api/v1/runs/:runId/scenarios", ({ params }) => {
        if (params.runId === fixture.run_id) {
          return HttpResponse.json({
            ...scenarioList(fixture),
            scenarios: [initialDefault.scenario, fixture.scenario],
          });
        }
        return HttpResponse.json(scenarioList(selected));
      }),
      http.get("*/api/v1/runs/:runId/metrics", ({ params, request }) => {
        if (params.runId === fixture.run_id) {
          return HttpResponse.json(metricsFixture);
        }
        const scenarioId = new URL(request.url).searchParams.get("scenario_id");
        requestedForNextRun.push(scenarioId);
        // The Runtime service can create a default manifest for an unknown ID.
        return HttpResponse.json(
          scenarioMetrics(foreignRunId, scenarioId ?? selected.scenario.id),
        );
      }),
    );

    const originalUrl = window.location.href;
    const originalHistoryState = window.history.state;
    const initialUrl = new URL(originalUrl);
    initialUrl.searchParams.set("scenario_id", fixture.scenario.id);
    window.history.replaceState(originalHistoryState, "", initialUrl);
    try {
      const { rerender } = renderWorkbench(fixture.run_id);
      await screen.findByRole("figure", {
        name: new RegExp(fixture.scenario.id),
      });
      expect(screen.getByRole("combobox", { name: "Scenario" })).toHaveValue(
        fixture.scenario.id,
      );

      rerender(<ScenarioWorkbench runId={selected.run_id} />);

      const manifest = await screen.findByRole("region", {
        name: "Scenario manifest",
      });
      expect(
        within(manifest).getByText(selected.scenario.policy_question),
      ).toBeVisible();
      const result = await screen.findByRole("figure");
      expect(requestedForNextRun).toEqual([selected.scenario.id]);
      expect(result).toHaveAccessibleName(
        "Policy cost: baseline, scenario and difference chart for scn_next_run",
      );
      expect(screen.getByRole("combobox", { name: "Scenario" })).toHaveValue(
        selected.scenario.id,
      );
      expect(screen.getByTestId("time-semantics-epoch")).toHaveTextContent(
        "Epoch not established",
      );
    } finally {
      window.history.replaceState(originalHistoryState, "", originalUrl);
    }
  });

  it.each([
    ["run envelope", { ...fixture, run_id: foreignRunId }],
    [
      "scenario baseline",
      {
        ...fixture,
        scenario: { ...fixture.scenario, baseline_run_id: foreignRunId },
      },
    ],
  ])(
    "withholds a scenario from a foreign %s in the listing",
    async (_, listing) => {
      const requestMetrics = vi.fn(() => HttpResponse.json(metricsFixture));
      server.use(
        http.get("*/api/v1/runs/:runId/scenarios", () =>
          HttpResponse.json(scenarioList(listing)),
        ),
        http.get("*/api/v1/runs/:runId/metrics", requestMetrics),
      );

      renderWorkbench(fixture.run_id);

      expect(await screen.findByRole("alert")).toHaveTextContent(
        "Unable to load scenarios.",
      );
      expect(
        screen.queryByText("No scenarios listed for this run"),
      ).not.toBeInTheDocument();
      expect(screen.getByRole("combobox", { name: "Scenario" })).toBeDisabled();
      expect(requestMetrics).not.toHaveBeenCalled();
      expect(
        screen.queryByRole("region", { name: "Scenario manifest" }),
      ).not.toBeInTheDocument();
      expect(screen.queryByRole("figure")).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("time-semantics-epoch"),
      ).not.toBeInTheDocument();
    },
  );

  const metric = metricsFixture.metrics.policy_cost;
  it.each([
    ["run envelope", { ...metricsFixture, run_id: foreignRunId }],
    [
      "manifest ID",
      {
        ...metricsFixture,
        scenario: { ...metricsFixture.scenario, id: "scn_wrong" },
      },
    ],
    [
      "manifest baseline",
      {
        ...metricsFixture,
        scenario: {
          ...metricsFixture.scenario,
          baseline_run_id: foreignRunId,
        },
      },
    ],
    [
      "metric scenario reference",
      {
        ...metricsFixture,
        metrics: {
          policy_cost: {
            ...metric,
            scenario_ref: { ...metric.scenario_ref, id: "scn_wrong" },
          },
        },
      },
    ],
    [
      "metric baseline reference",
      {
        ...metricsFixture,
        metrics: {
          policy_cost: {
            ...metric,
            scenario_ref: {
              ...metric.scenario_ref,
              baseline_run_id: foreignRunId,
            },
          },
        },
      },
    ],
    [
      "saved revision",
      metricsWithManifest({
        ...saved.scenario,
        manifest_hash: retainedManifestHash,
        revision: 1,
      }),
      saved,
    ],
    [
      "saved manifest hash",
      metricsWithManifest({
        ...saved.scenario,
        manifest_hash: retainedManifestHash,
      }),
      saved,
    ],
    [
      "saved metric manifest hash",
      metricsWithManifest(saved.scenario, retainedManifestHash),
      saved,
    ],
    [
      "generated scenario definition",
      metricsWithManifest(
        {
          ...generated.scenario,
          policy_question: "A different policy question",
        },
        retainedManifestHash,
      ),
      generatedListing,
    ],
    [
      "generated snapshot",
      metricsWithManifest(
        {
          ...generated.scenario,
          temporal_scope: {
            ...metricsFixture.scenario.temporal_scope,
            snapshot_id: "different_snapshot",
          },
        },
        retainedManifestHash,
      ),
      generatedListing,
    ],
    [
      "generated metric manifest hashes",
      {
        ...generated,
        metrics: {
          ...generated.metrics,
          alternate: {
            ...metric,
            metric_id: "alternate",
            scenario_ref: {
              ...metric.scenario_ref,
              manifest_hash: retainedManifestHash,
            },
          },
        },
      },
      generatedListing,
    ],
  ])(
    "withholds the result and epoch on a mismatched %s",
    async (_, packet, listing = fixture) => {
      const requestMetrics = vi.fn(() => HttpResponse.json(packet));
      server.use(
        http.get("*/api/v1/runs/:runId/scenarios", () =>
          HttpResponse.json(scenarioList(listing)),
        ),
        http.get("*/api/v1/runs/:runId/metrics", requestMetrics),
      );

      renderWorkbench(fixture.run_id);

      expect(
        await screen.findByRole("region", { name: "Scenario manifest" }),
      ).toBeVisible();
      expect(await screen.findByRole("alert")).toHaveTextContent(/metrics/i);
      expect(
        screen.queryByText("No scenario metrics available."),
      ).not.toBeInTheDocument();
      expect(requestMetrics).toHaveBeenCalledOnce();
      expect(screen.queryByRole("figure")).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("time-semantics-epoch"),
      ).not.toBeInTheDocument();
    },
  );

  it.each([
    ["saved", saved, "This draft has no model result."],
    ["generated", generated, "No scenario metrics available."],
  ] as const)(
    "retains the %s inputs without inventing a projection",
    async (_, payload, message) => {
      server.use(
        http.get("*/api/v1/runs/:runId/scenarios", () =>
          HttpResponse.json(scenarioList(payload)),
        ),
        http.get("*/api/v1/runs/:runId/metrics", () =>
          HttpResponse.json({ ...payload, metrics: {} }),
        ),
      );
      renderWorkbench(payload.run_id);
      expect(
        await screen.findByText(message, { exact: false }),
      ).toBeInTheDocument();
      expect(screen.getByRole("combobox", { name: "Scenario" })).toHaveValue(
        payload.scenario.id,
      );
      expect(screen.queryByRole("figure")).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("time-semantics-epoch"),
      ).not.toBeInTheDocument();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    },
  );

  it("withholds cached preview rows even when the draft and reference hashes match", async () => {
    server.use(
      http.get("*/api/v1/runs/:runId/scenarios", () =>
        HttpResponse.json(scenarioList(saved)),
      ),
      http.get("*/api/v1/runs/:runId/metrics", () => HttpResponse.json(saved)),
    );
    renderWorkbench(saved.run_id);
    expect(
      await screen.findByText(/comparison hidden.*draft/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Scenario" })).toHaveValue(
      saved.scenario.id,
    );
    expect(screen.queryByRole("figure")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("time-semantics-epoch"),
    ).not.toBeInTheDocument();
  });

  it("reports an explicit empty scenario list without inferring support", async () => {
    const requestMetrics = vi.fn(() => HttpResponse.json(metricsFixture));
    server.use(
      http.get("*/api/v1/runs/:runId/scenarios", () =>
        HttpResponse.json({ ...scenarioList(fixture), scenarios: [] }),
      ),
      http.get("*/api/v1/runs/:runId/metrics", requestMetrics),
    );

    renderWorkbench(fixture.run_id);

    expect(
      await screen.findByRole("combobox", { name: "Scenario" }),
    ).toBeDisabled();
    expect(
      (await screen.findAllByText("No scenarios listed for this run")).length,
    ).toBeGreaterThan(0);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText("Loading scenarios...")).not.toBeInTheDocument();
    expect(requestMetrics).not.toHaveBeenCalled();
  });

  it("reports a scenario-list request failure without claiming an empty response", async () => {
    server.use(
      http.get(
        "*/api/v1/runs/:runId/scenarios",
        () => new HttpResponse(null, { status: 503 }),
      ),
    );

    renderWorkbench(fixture.run_id);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Unable to load scenarios.",
    );
    expect(
      screen.queryByText("No scenarios listed for this run"),
    ).not.toBeInTheDocument();
  });

  it("reports a metrics request failure separately from an empty result", async () => {
    server.use(
      http.get("*/api/v1/runs/:runId/scenarios", () =>
        HttpResponse.json(scenarioList(fixture)),
      ),
      http.get(
        "*/api/v1/runs/:runId/metrics",
        () => new HttpResponse(null, { status: 503 }),
      ),
    );

    renderWorkbench(fixture.run_id);

    expect(await screen.findByRole("alert")).toHaveTextContent(/metrics/i);
    expect(
      screen.queryByText("No scenario metrics available."),
    ).not.toBeInTheDocument();
  });
});
