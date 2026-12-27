import { describe, expect, it } from "vitest";

import type { ControlJobResponse } from "@/api/hooks/useControlJobStatus";

import { programPlanning } from "./programPlanning";

const reviewRef = {
  artifact_id: `sha256:${"1".repeat(64)}`,
  kind: "runtime.quality.program_composition_review",
  media_type: "application/json",
  manifest_profile_sha256: `sha256:${"a".repeat(64)}`,
} as const;

const selectionRef = {
  artifact_id: `sha256:${"2".repeat(64)}`,
  kind: "runtime.quality.program_composition_selection",
  media_type: "application/json",
  manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
} as const;

const noExecution = {
  n4_status: "not_run",
  n5_status: "not_run",
  n8_status: "not_run",
  n9_status: "not_run",
  s8_status: "not_run",
  simulation_status: "not_run",
  publication_status: "not_run",
};

function completedJob(
  progress: Record<string, unknown>,
  overrides: Record<string, unknown> = {},
) {
  return {
    job_id: "job-parent",
    run_id: "run-parent",
    kind: "natural_language_run",
    state: "completed",
    effective_execution_profile: "dev",
    progress,
    ...overrides,
  } as unknown as ControlJobResponse;
}

function reviewProgress(overrides: Record<string, unknown> = {}) {
  return {
    state: "completed",
    stage: "program_composition_review",
    execution_intent_band: "candidate_only",
    run_id: "run-parent",
    core_run_id: "core-parent",
    core_run_attempt: 1,
    ...noExecution,
    producer_cost_projection_status: "reconciled",
    cost_events: [{ event_id: "parent-preflight" }],
    program_review_ref: reviewRef,
    program_review_status: "candidate_relation",
    program_review_authority_purpose: "candidate_review_only",
    program_review_relation: "one_of_bundles",
    program_review_group_member_ids: [
      "home_repair",
      "cash_support",
      "relocation",
    ],
    program_review_unresolved_member_ids: [],
    program_review_option_count: 2,
    program_review_options: [
      ["home_repair", "cash_support"],
      ["cash_support", "relocation"],
    ],
    ...overrides,
  };
}

function selectedProgress(overrides: Record<string, unknown> = {}) {
  return {
    state: "completed",
    stage: "program_composition_selection",
    execution_intent_band: "candidate_only",
    run_id: "run-child",
    core_run_id: "core-child",
    core_run_attempt: 2,
    ...noExecution,
    candidate_proposal_ref: null,
    capacity_candidate_handoff_ref: null,
    producer_cost_projection_status: "reconciled",
    cost_events: [],
    program_selection_status: "selected_for_planning",
    program_selection_authority_purpose: "candidate_planning_only",
    program_selection_relation: "one_of_bundles",
    program_selection_ref: selectionRef,
    program_selection_choice: {
      parent_job_id: "job-parent",
      review_ref: reviewRef,
      member_ids: ["home_repair", "cash_support"],
    },
    program_selection_levers: [
      { lever_id: "home_repair" },
      { lever_id: "cash_support" },
    ],
    ...overrides,
  };
}

describe("programPlanning", () => {
  it.each([
    ["one_of", [["a"], ["b"]]],
    ["all_of", [["a", "b"]]],
  ] as const)("shows the complete %s relation", (kind, groups) => {
    const progress = reviewProgress({
      program_review_relation: kind,
      program_review_group_member_ids: ["a", "b"],
      program_review_option_count: groups.length,
      program_review_options: groups,
    });
    expect(programPlanning(completedJob(progress))).toMatchObject({
      kind: "review",
      relation: kind,
      choices: groups.map((member_ids) => ({ member_ids })),
    });
  });

  it("projects complete bundles in source order, including a shared member", () => {
    expect(programPlanning(completedJob(reviewProgress()))).toEqual({
      kind: "review",
      relation: "one_of_bundles",
      choices: [
        {
          parent_job_id: "job-parent",
          review_ref: reviewRef,
          member_ids: ["home_repair", "cash_support"],
        },
        {
          parent_job_id: "job-parent",
          review_ref: reviewRef,
          member_ids: ["cash_support", "relocation"],
        },
      ],
    });
  });

  it("returns only unresolved members for a partial group", () => {
    const progress = reviewProgress({
      program_review_group_member_ids: ["home_repair", "cash_support"],
      program_review_unresolved_member_ids: ["relocation"],
      program_review_option_count: 0,
      program_review_options: [],
      program_review_limitation_code: "program_membership_unresolved",
    });

    expect(programPlanning(completedJob(progress))).toEqual({
      kind: "limited",
      unresolved: ["relocation"],
    });
  });

  it("keeps an unavailable reviewed source limited without exposing its prior choices", () => {
    const progress = {
      state: "completed",
      stage: "program_composition_review",
      execution_intent_band: "candidate_only",
      run_id: "run-parent",
      core_run_id: "core-parent",
      ...noExecution,
      producer_cost_projection_status: "not_established",
      program_review_status: "not_established",
      program_review_limitation_code: "program_review_source_unavailable",
      program_review_option_count: 0,
    };

    expect(programPlanning(completedJob(progress))).toEqual({
      kind: "limited",
      unresolved: [],
    });
  });

  it("limits an ambiguous reviewed relation without inventing selectable choices", () => {
    const progress = reviewProgress({
      program_review_status: "conditional",
      program_review_relation: null,
      program_review_options: [],
      program_review_option_count: 0,
    });

    expect(programPlanning(completedJob(progress))).toEqual({
      kind: "limited",
      unresolved: [],
    });
  });

  it("projects an exact selected planning receipt with its profiled reference", () => {
    expect(
      programPlanning(
        completedJob(selectedProgress(), {
          job_id: "job-child",
          run_id: "run-child",
        }),
      ),
    ).toEqual({
      kind: "selected",
      relation: "one_of_bundles",
      choice: {
        parent_job_id: "job-parent",
        review_ref: reviewRef,
        member_ids: ["home_repair", "cash_support"],
      },
      selectionRef,
    });
  });

  it("keeps an unavailable selection limited without exposing a partial receipt", () => {
    const progress = {
      state: "completed",
      stage: "program_composition_selection",
      execution_intent_band: "candidate_only",
      run_id: "run-child",
      core_run_id: "core-child",
      ...noExecution,
      producer_cost_projection_status: "not_established",
      program_selection_status: "not_established",
      program_selection_limitation_code: "program_selection_source_unavailable",
    };

    expect(
      programPlanning(
        completedJob(progress, {
          job_id: "job-child",
          run_id: "run-child",
        }),
      ),
    ).toEqual({ kind: "limited", unresolved: [] });
  });

  it.each([
    ["wrong job kind", { kind: "workflow_run" }],
    ["unfinished job", { state: "running" }],
    ["non-dev profile", { effective_execution_profile: "research" }],
    ["empty job id", { job_id: "" }],
  ])("withholds review data for %s", (_name, override) => {
    expect(
      programPlanning(completedJob(reviewProgress(), override)),
    ).toBeNull();
  });

  it.each([
    [
      "a single member posing as a group",
      {
        program_review_relation: "one_of",
        program_review_group_member_ids: ["a"],
        program_review_options: [["a"]],
        program_review_option_count: 1,
      },
    ],
    [
      "wrong source kind",
      { program_review_ref: { ...reviewRef, kind: "runtime.quality.other" } },
    ],
    [
      "missing source profile",
      {
        program_review_ref: {
          ...reviewRef,
          manifest_profile_sha256: undefined,
        },
      },
    ],
    [
      "unreconciled producer",
      { producer_cost_projection_status: "not_established" },
    ],
    ["missing reconciled events", { cost_events: undefined }],
    ["an attempted simulation", { simulation_status: "completed" }],
    [
      "overlapping unresolved member",
      { program_review_unresolved_member_ids: ["cash_support"] },
    ],
    [
      "incomplete bundle denominator",
      { program_review_options: [["home_repair"]] },
    ],
    [
      "non-null proposal",
      { candidate_proposal_ref: { artifact_id: "candidate" } },
    ],
    ["mismatched job run", { run_id: "other-run" }],
    ["invalid present attempt", { core_run_attempt: null }],
  ])("rejects a mismatched review %s", (_name, change) => {
    const progress = reviewProgress(change);
    expect(programPlanning(completedJob(progress))).toBeNull();
  });

  it.each([
    ["nonempty cost events", { cost_events: [{ event_id: "unexpected" }] }],
    ["a missing planning stage", { simulation_status: undefined }],
    ["executed simulation", { simulation_status: "completed" }],
    [
      "changed selected members",
      { program_selection_levers: [{ lever_id: "relocation" }] },
    ],
    ["wrong selected source", { program_selection_ref: reviewRef }],
    ["two chosen as one", { program_selection_relation: "one_of" }],
    ["wrong relation", { program_selection_relation: "conditional" }],
    ["invalid present attempt", { core_run_attempt: 0 }],
    [
      "same parent job",
      {
        program_selection_choice: {
          parent_job_id: "job-child",
          review_ref: reviewRef,
          member_ids: ["home_repair", "cash_support"],
        },
      },
    ],
    [
      "conflicting review metadata",
      { program_review_status: "candidate_relation" },
    ],
  ])("rejects a mismatched selected receipt with %s", (_name, change) => {
    expect(
      programPlanning(
        completedJob(selectedProgress(change), {
          job_id: "job-child",
          run_id: "run-child",
        }),
      ),
    ).toBeNull();
  });

  it("does not require an attempt field that the job response does not provide", () => {
    const progress: Record<string, unknown> = selectedProgress();
    delete progress.core_run_attempt;

    expect(
      programPlanning(
        completedJob(progress, {
          job_id: "job-child",
          run_id: "run-child",
        }),
      )?.kind,
    ).toBe("selected");
  });
});
