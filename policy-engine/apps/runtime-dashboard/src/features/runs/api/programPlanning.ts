import { z } from "zod";

import type { ControlJobResponse } from "@/api/hooks/useControlJobStatus";
import { coreArtifactRefSchema } from "@/shared/lib/domain/evidence";
import { asRecord } from "@/shared/lib/parsing";

const REVIEW_KIND = "runtime.quality.program_composition_review";
const SELECTION_KIND = "runtime.quality.program_composition_selection";
const PROFILE_SHA256 = /^sha256:[0-9a-f]{64}$/;

const reviewRefSchema = coreArtifactRefSchema
  .extend({
    kind: z.literal(REVIEW_KIND),
    media_type: z.literal("application/json"),
    manifest_profile_sha256: z.string().regex(PROFILE_SHA256),
  })
  .strict();

const selectionRefSchema = coreArtifactRefSchema
  .extend({
    kind: z.literal(SELECTION_KIND),
    media_type: z.literal("application/json"),
    manifest_profile_sha256: z.string().regex(PROFILE_SHA256),
  })
  .strict();

const programChoiceSchema = z
  .object({
    parent_job_id: z.string().min(1),
    review_ref: reviewRefSchema,
    member_ids: z.array(z.string().min(1)),
  })
  .strict()
  .superRefine((choice, context) => {
    if (
      choice.parent_job_id.trim() !== choice.parent_job_id ||
      choice.member_ids.length === 0 ||
      choice.member_ids.some((member) => member.trim() !== member) ||
      new Set(choice.member_ids).size !== choice.member_ids.length
    ) {
      context.addIssue({
        code: "custom",
        message: "program_choice_not_canonical",
      });
    }
  });

const relations = ["one_of", "all_of", "one_of_bundles"] as const;
type ProgramRelation = (typeof relations)[number];

export type ProgramChoice = z.infer<typeof programChoiceSchema>;
export type ProgramReviewRef = z.infer<typeof reviewRefSchema>;
export type ProgramSelectionRef = z.infer<typeof selectionRefSchema>;

export type ProgramPlanning =
  | { kind: "limited"; unresolved: string[] }
  | { kind: "review"; relation: ProgramRelation; choices: ProgramChoice[] }
  | {
      kind: "selected";
      relation: ProgramRelation;
      choice: ProgramChoice;
      selectionRef: ProgramSelectionRef;
    };

function isMemberId(value: unknown): value is string {
  return (
    typeof value === "string" && value.length > 0 && value.trim() === value
  );
}

function memberIds(value: unknown): string[] | null {
  if (!Array.isArray(value) || !value.every(isMemberId)) return null;
  const ids = value as string[];
  return new Set(ids).size === ids.length ? ids : null;
}

function options(value: unknown): string[][] | null {
  if (!Array.isArray(value)) return null;
  const parsed: string[][] = [];
  for (const row of value) {
    const ids = memberIds(row);
    if (!ids || ids.length === 0) return null;
    parsed.push(ids);
  }
  return parsed;
}

function relation(value: unknown): ProgramRelation | null {
  return typeof value === "string" &&
    relations.includes(value as ProgramRelation)
    ? (value as ProgramRelation)
    : null;
}

function sameMembers(left: readonly string[], right: readonly string[]) {
  return (
    left.length === right.length &&
    left.every((member, index) => member === right[index])
  );
}

function hasCompleteOptions(
  kind: ProgramRelation,
  group: readonly string[],
  candidates: readonly (readonly string[])[],
) {
  if (candidates.length === 0) return false;
  const uniqueOptions = new Set(
    candidates.map((candidate) => JSON.stringify(candidate)),
  );
  if (uniqueOptions.size !== candidates.length) return false;

  if (kind === "one_of") {
    return (
      candidates.length === group.length &&
      candidates.every((candidate, index) =>
        sameMembers(candidate, [group[index]!]),
      )
    );
  }
  if (kind === "all_of") {
    return candidates.length === 1 && sameMembers(candidates[0]!, group);
  }

  if (candidates.length < 2) return false;
  const positions = new Map(group.map((member, index) => [member, index]));
  const covered = new Set<string>();
  for (const candidate of candidates) {
    let prior = -1;
    for (const member of candidate) {
      const current = positions.get(member);
      if (current === undefined || current <= prior) return false;
      prior = current;
      covered.add(member);
    }
  }
  return covered.size === group.length;
}

function validOptionalAttempt(progress: Record<string, unknown>) {
  const attempt = progress.core_run_attempt;
  return (
    attempt === undefined ||
    (typeof attempt === "number" &&
      Number.isSafeInteger(attempt) &&
      attempt > 0)
  );
}

const executionStages = [
  "n4_status",
  "n5_status",
  "n8_status",
  "n9_status",
  "s8_status",
  "simulation_status",
  "publication_status",
] as const;

const selectionFields = [
  "program_selection_ref",
  "program_selection_choice",
  "program_selection_relation",
  "program_selection_status",
  "program_selection_authority_purpose",
  "program_selection_limitation_code",
  "program_selection_levers",
] as const;

const reviewDataFields = [
  "program_review_ref",
  "program_review_relation",
  "program_review_options",
  "program_review_option_spans",
  "program_review_group_member_ids",
  "program_review_unresolved_member_ids",
  "program_review_authority_purpose",
] as const;

const reviewFields = [
  "program_review_status",
  "program_review_limitation_code",
  "program_review_option_count",
  ...reviewDataFields,
] as const;

function stagesNotRun(progress: Record<string, unknown>) {
  return executionStages.every((stage) => progress[stage] === "not_run");
}

function hasAnyField(
  progress: Record<string, unknown>,
  fields: readonly string[],
) {
  return fields.some((field) => Object.hasOwn(progress, field));
}

function completedPlanningJob(
  job: ControlJobResponse,
  progress: Record<string, unknown>,
) {
  if (
    job.kind !== "natural_language_run" ||
    job.state !== "completed" ||
    job.effective_execution_profile !== "dev" ||
    progress.state !== "completed" ||
    progress.candidate_proposal_ref != null ||
    progress.capacity_candidate_handoff_ref != null ||
    !stagesNotRun(progress) ||
    progress.execution_intent_band !== "candidate_only" ||
    typeof job.job_id !== "string" ||
    job.job_id.trim() !== job.job_id ||
    job.job_id.length === 0 ||
    typeof job.run_id !== "string" ||
    job.run_id.trim() !== job.run_id ||
    job.run_id.length === 0 ||
    typeof progress.run_id !== "string" ||
    progress.run_id.trim() !== progress.run_id ||
    progress.run_id.length === 0 ||
    progress.run_id !== job.run_id ||
    typeof progress.core_run_id !== "string" ||
    progress.core_run_id.trim() !== progress.core_run_id ||
    !progress.core_run_id.trim() ||
    !validOptionalAttempt(progress)
  ) {
    return false;
  }
  return true;
}

function limited(unresolved: string[]): ProgramPlanning {
  return { kind: "limited", unresolved };
}

function unavailableReview(
  progress: Record<string, unknown>,
): ProgramPlanning | null {
  const count = progress.program_review_option_count;
  const code = progress.program_review_limitation_code;
  if (
    count !== 0 ||
    code !== "program_review_source_unavailable" ||
    progress.producer_cost_projection_status !== "not_established" ||
    Object.hasOwn(progress, "cost_events") ||
    hasAnyField(progress, [...reviewDataFields, ...selectionFields])
  ) {
    return null;
  }
  return limited([]);
}

function reviewPlanning(
  job: ControlJobResponse,
  progress: Record<string, unknown>,
): ProgramPlanning | null {
  const status = progress.program_review_status;
  if (status === "not_established") return unavailableReview(progress);

  const ref = reviewRefSchema.safeParse(progress.program_review_ref);
  const group = memberIds(progress.program_review_group_member_ids);
  const unresolved = memberIds(progress.program_review_unresolved_member_ids);
  const candidateOptions = options(progress.program_review_options);
  const count = progress.program_review_option_count;
  if (
    !ref.success ||
    progress.program_review_authority_purpose !== "candidate_review_only" ||
    progress.producer_cost_projection_status !== "reconciled" ||
    !Array.isArray(progress.cost_events) ||
    hasAnyField(progress, selectionFields) ||
    !group ||
    !unresolved ||
    !candidateOptions ||
    typeof count !== "number" ||
    !Number.isSafeInteger(count) ||
    count !== candidateOptions.length ||
    candidateOptions.some((candidate) =>
      candidate.some((member) => !group.includes(member)),
    ) ||
    unresolved.some((member) => group.includes(member)) ||
    candidateOptions.some((candidate) =>
      candidate.some((member) => unresolved.includes(member)),
    )
  ) {
    return null;
  }

  if (status !== "candidate_relation") {
    if (
      (status !== "ambiguous" && status !== "conditional") ||
      progress.program_review_relation !== null ||
      count !== 0
    )
      return null;
    const code = progress.program_review_limitation_code;
    if (
      unresolved.length > 0
        ? code !== "program_membership_unresolved"
        : code !== undefined
    ) {
      return null;
    }
    return limited(unresolved);
  }

  const kind = relation(progress.program_review_relation);
  if (!kind || group.length < 2) return null;
  if (unresolved.length > 0) {
    return count === 0 &&
      progress.program_review_limitation_code ===
        "program_membership_unresolved"
      ? limited(unresolved)
      : null;
  }
  if (Object.hasOwn(progress, "program_review_limitation_code")) return null;
  if (!hasCompleteOptions(kind, group, candidateOptions)) return null;

  return {
    kind: "review",
    relation: kind,
    choices: candidateOptions.map((member_ids) => ({
      parent_job_id: job.job_id,
      review_ref: ref.data,
      member_ids,
    })),
  };
}

function unavailableSelection(
  progress: Record<string, unknown>,
): ProgramPlanning | null {
  const code = progress.program_selection_limitation_code;
  if (
    progress.program_selection_status !== "not_established" ||
    code !== "program_selection_source_unavailable" ||
    progress.producer_cost_projection_status !== "not_established" ||
    Object.hasOwn(progress, "cost_events") ||
    hasAnyField(progress, [
      ...reviewFields,
      ...selectionFields.filter(
        (field) =>
          field !== "program_selection_status" &&
          field !== "program_selection_limitation_code",
      ),
    ])
  ) {
    return null;
  }
  return limited([]);
}

function selectedPlanning(
  job: ControlJobResponse,
  progress: Record<string, unknown>,
): ProgramPlanning | null {
  if (progress.program_selection_status === "not_established") {
    return unavailableSelection(progress);
  }

  const selectedRef = selectionRefSchema.safeParse(
    progress.program_selection_ref,
  );
  const choice = programChoiceSchema.safeParse(
    progress.program_selection_choice,
  );
  const kind = relation(progress.program_selection_relation);
  const leverIds = Array.isArray(progress.program_selection_levers)
    ? memberIds(
        progress.program_selection_levers.map(
          (lever) => asRecord(lever)?.lever_id,
        ),
      )
    : null;
  if (
    !selectedRef.success ||
    !choice.success ||
    !kind ||
    progress.program_selection_status !== "selected_for_planning" ||
    progress.program_selection_authority_purpose !==
      "candidate_planning_only" ||
    choice.data.parent_job_id === job.job_id ||
    progress.producer_cost_projection_status !== "reconciled" ||
    !Array.isArray(progress.cost_events) ||
    progress.cost_events.length !== 0 ||
    hasAnyField(progress, reviewFields) ||
    Object.hasOwn(progress, "program_selection_limitation_code") ||
    !leverIds ||
    (kind === "one_of" && leverIds.length !== 1) ||
    (kind === "all_of" && leverIds.length < 2) ||
    !sameMembers(choice.data.member_ids, leverIds)
  ) {
    return null;
  }

  return {
    kind: "selected",
    relation: kind,
    choice: choice.data,
    selectionRef: selectedRef.data,
  };
}

/** Project a fresh completed candidate-program review or planning selection. */
export function programPlanning(
  job: ControlJobResponse,
): ProgramPlanning | null {
  const progress = asRecord(job.progress);
  if (!progress || !completedPlanningJob(job, progress)) return null;

  if (progress.stage === "program_composition_review") {
    return reviewPlanning(job, progress);
  }
  if (progress.stage === "program_composition_selection") {
    return selectedPlanning(job, progress);
  }
  return null;
}
