import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";

import type { RunDesignWorkspace as Workspace } from "@/features/runs/api/useRunDesignWorkspace";
import { server } from "@/test/msw/server";
import { renderWithProviders } from "@/test/render";

import { CaseRolloutWorkspace } from "./CaseRolloutWorkspace";

const runId = "R_l10_district_access";

function ref(kind: string, digit: string) {
  return {
    artifact_id: `sha256:${digit.repeat(64)}`,
    kind,
    manifest_profile_sha256: `sha256:${"a".repeat(64)}`,
    media_type: "application/json",
  };
}

const manifestRef = ref("core.run_manifest", "0");
const baseline: Workspace = {
  alternatives: [
    {
      assumed_incremental_effect: "21.0",
      cost_with_delay_minor: 2300,
      delivered_people: 21,
      limitations: ["A declared study assumption remains."],
      next_signal: "Observe comparison group exposure.",
      route_status: "feasible",
      stop_condition: "Pause if the comparison group is exposed.",
      strategy_id: "staged",
      study_reasons: ["The study is conditional on exchangeability."],
      study_status: "conditional",
    },
    {
      assumed_incremental_effect: "0",
      cost_with_delay_minor: 5400,
      delivered_people: 0,
      limitations: ["No new delivery."],
      next_signal: "Observe the next waiting cohort.",
      route_status: "conditional",
      stop_condition: "Reopen if capacity changes.",
      strategy_id: "observe_no_change",
      study_reasons: [],
      study_status: "unavailable",
    },
  ],
  authority_purpose: "local_candidate_review",
  candidate_strategy_id: "staged",
  case_id: "district-access",
  counterexample_candidate_strategy_id: "observe_no_change",
  counterexample_claim: {
    blocked_reasons: ["Verify the comparison group before release."],
    claim_id: "district-access-spillover-rival",
    counterevidence_refs: [ref("runtime.quality.rollout_evaluation", "2")],
    publishability: "review_required",
    support_status: "contested",
    text: "Exposure in the comparison group prevents identifying the effect.",
  },
  currency: "USD",
  missing_input_policy: "show-available-hold-release.v1",
  missing_inputs: [],
  outcome_id: "timely_access_score",
  outcome_unit: "score_point",
  owner: "district service office",
  release_status: "held_for_authorized_review",
  rollout_ref: ref("runtime.quality.rollout_evaluation", "1"),
  rule_version: "run-design-workspace.v1",
  run_id: runId,
  run_manifest_ref: manifestRef,
  scope: { channel: "counter", district: "north", group: "resident" },
  status: "complete",
};

function serve(projection: Workspace) {
  server.use(
    http.get(`*/api/v1/runs/${runId}/design-workspace`, () =>
      HttpResponse.json(projection),
    ),
  );
}

function renderWorkspace() {
  return renderWithProviders(
    <CaseRolloutWorkspace manifestRef={manifestRef} runId={runId} />,
  );
}

describe("the selected local rollout workspace", () => {
  beforeEach(() => localStorage.clear());

  it("connects the next action to the choice and reopens the exact saved edition", async () => {
    serve(baseline);
    const actor = userEvent.setup();
    const view = renderWorkspace();
    const workspace = await screen.findByTestId("case-rollout-workspace");
    const selector = within(workspace).getByRole("combobox", {
      name: "Your rollout option",
    });
    const save = within(workspace).getByRole("button", {
      name: "Save choice on this device",
    });
    expect(save).toBeDisabled();
    expect(save).toHaveAccessibleDescription(
      "Choose an available option to save it.",
    );
    expect(
      within(workspace).getByText("Causal effect remains conditional"),
    ).toBeVisible();
    expect(within(workspace).getByText("Contested")).toBeVisible();
    expect(
      within(workspace).getByText("Release is held for authorized review."),
    ).toBeVisible();
    await actor.selectOptions(selector, "staged");
    expect(save).toBeEnabled();
    expect(save).toHaveAccessibleDescription(
      "Save the selected option for this edition.",
    );
    await actor.click(save);
    expect(save).toBeDisabled();
    expect(save).toHaveAccessibleDescription(
      "Choice saved for this exact edition on this device for 24 hours.",
    );
    view.unmount();

    const fresh = renderWorkspace();
    expect(
      await screen.findByRole("combobox", { name: "Your rollout option" }),
    ).toHaveValue("staged");
    fresh.unmount();

    // Keep run, status and option count fixed while the selected comparison changes.
    serve({
      ...baseline,
      rollout_ref: ref("runtime.quality.rollout_evaluation", "3"),
    });
    renderWorkspace();
    expect(
      await screen.findByRole("combobox", { name: "Your rollout option" }),
    ).toHaveValue("");
  });

  it("disallows an infeasible option even while the run and bundle retain their markers", async () => {
    serve({
      ...baseline,
      alternatives: baseline.alternatives.map((alternative) =>
        alternative.strategy_id === "staged"
          ? { ...alternative, route_status: "infeasible" }
          : alternative,
      ),
    });
    renderWorkspace();
    const selector = await screen.findByRole("combobox", {
      name: "Your rollout option",
    });
    expect(
      within(selector).getByRole("option", { name: /Deliver in stages/ }),
    ).toBeDisabled();
    expect(
      within(selector).getByRole("option", {
        name: /Keep the current measure/,
      }),
    ).toBeEnabled();
  });

  it("offers a fresh protected read after a transient failure", async () => {
    let reads = 0;
    server.use(
      http.get(`*/api/v1/runs/${runId}/design-workspace`, () => {
        reads += 1;
        return reads === 1
          ? HttpResponse.json(
              { detail: "Local read deadline expired" },
              { status: 503 },
            )
          : HttpResponse.json(baseline);
      }),
    );
    renderWorkspace();
    const retry = await screen.findByRole("button", { name: "Retry" });
    expect(
      screen.getByText(
        "The selected rollout comparison could not be reopened.",
      ),
    ).toHaveAttribute("role", "status");
    expect(
      screen.queryByTestId("case-rollout-workspace"),
    ).not.toBeInTheDocument();
    await userEvent.setup().click(retry);
    expect(await screen.findByTestId("case-rollout-workspace")).toBeVisible();
    expect(reads).toBe(2);
  });

  it("withholds the options when the selected manifest profile differs", async () => {
    serve({
      ...baseline,
      run_manifest_ref: {
        ...manifestRef,
        manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
      },
    });
    renderWorkspace();
    expect(
      await screen.findByText(
        "The selected rollout comparison could not be reopened.",
      ),
    ).toHaveAttribute("role", "status");
    expect(
      screen.queryByTestId("case-rollout-workspace"),
    ).not.toBeInTheDocument();
  });
});
