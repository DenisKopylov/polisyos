import type {
  CandidateCapacityCase,
  RunPaperPacket,
} from "@/features/runs/api/useRunPaper";
import { runPaperPacketFixture } from "@/test/fixtures/runPaper";

const digest = (character: string) => `sha256:${character.repeat(64)}`;

export function candidateCapacityCaseFixture(): CandidateCapacityCase {
  return {
    availability: "candidate_capacity",
    authority_purpose: "candidate_only",
    capacity_handoff_ref: {
      artifact_id: digest("1"),
      kind: "runtime.quality.capacity_candidate_handoff",
      manifest_profile_sha256: digest("a"),
      media_type: "application/json",
    },
    framing_revision_ref: {
      artifact_id: digest("2"),
      kind: "runtime.quality.problem_framing_revision",
      manifest_profile_sha256: digest("b"),
      media_type: "application/json",
    },
    frame_scope_ref: digest("3"),
    data_snapshot_ref: {
      artifact_id: digest("4"),
      kind: "fabric.data_snapshot",
      manifest_profile_sha256: digest("c"),
      media_type: "application/json",
    },
    search_ref: {
      artifact_id: digest("5"),
      kind: "runtime.quality.search_scale.selection",
      manifest_profile_sha256: digest("d"),
      media_type: "application/json",
    },
    selected_program_id: digest("6"),
    measurement_basis: {
      mode: "assumptions_only",
      measured_input_count: 0,
      assumed_input_count: 2,
      equation_derivation: "not_established",
      source_currentness: "not_established",
    },
    comparison: {
      selected: {
        request_key: digest("7"),
        candidate_id: digest("6"),
        do: { staffed_hours: 51 },
        values: [
          [66, 30],
          [66, 36],
        ],
        engine: "fixture_capacity_engine",
        actual_worlds: 1,
        actual_draws: 1,
      },
      alternatives: [
        {
          request_key: digest("8"),
          candidate_id: digest("9"),
          do: { staffed_hours: 50 },
          values: [
            [66, 30],
            [66, 34],
          ],
          engine: "fixture_capacity_engine",
          actual_worlds: 1,
          actual_draws: 1,
        },
      ],
      outcome_path: [
        { period: 1, overall: "roads_slots", protected: "parks_slots" },
        { period: 2, overall: "roads_slots", protected: "parks_slots" },
      ],
      known_at: "2026-09-01T00:00:00Z",
      world_scope: "linden-quay-week",
      protected_minimum: 36,
      limits: [
        "conditional_model_capacity",
        "snapshot_derivation_not_established",
        "no_completion_forecast",
        "no_causal_effect",
        "no_implementation_cost",
        "no_decision_or_publication_authority",
      ],
    },
  };
}

export function candidateCapacityPacketFixture(): RunPaperPacket {
  const caseRecord = candidateCapacityCaseFixture();
  const handoff = caseRecord.capacity_handoff_ref;
  return {
    ...runPaperPacketFixture(),
    case_record: caseRecord,
    artifact_links: [
      {
        artifact_ref: handoff,
        href: `/api/v1/artifacts/${handoff.artifact_id}?${new URLSearchParams({
          manifest_profile_sha256: handoff.manifest_profile_sha256 ?? "",
        }).toString()}`,
        relation: "run_output",
      },
    ],
  };
}
