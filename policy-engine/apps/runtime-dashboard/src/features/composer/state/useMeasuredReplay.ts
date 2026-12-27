import { useEffect, useState } from "react";
import { useLocation } from "react-router-dom";

import type { components } from "@/api/types";
import { readAuthSessionGeneration } from "@/app/auth/authSession";
import { useAuthz } from "@/app/authz/AuthzProvider";
import { loadMeasuredFraming } from "@/features/problemFraming";
import { useRunPaper } from "@/features/runs";
import { measuredReplaySearch } from "../domain/measuredReplay";

type Source = {
  runId: string;
  framing: Awaited<ReturnType<typeof loadMeasuredFraming>>;
  snapshotId: string;
  snapshotProfile: string;
  handoff: components["schemas"]["ArtifactRef-Output"];
};

type Fields = {
  nlRequest: string;
  nlDataSourceRef: string;
  nlDataSourceProfileSha256: string;
};

function matches(source: Source, fields: Fields) {
  return (
    fields.nlRequest.trim() === source.framing.question &&
    fields.nlDataSourceRef.trim() === source.snapshotId &&
    fields.nlDataSourceProfileSha256.trim() === source.snapshotProfile
  );
}

/** Reopen one pinned report and its owned framing only for the active session. */
export function useMeasuredReplay(
  fromRunId: string | null | undefined,
  fields: Fields,
  hasOtherFraming: boolean,
) {
  const { search } = useLocation();
  const authz = useAuthz();
  const actor = authz.user;
  const generation = authz.sessionGeneration;
  const requested = new URLSearchParams(search).has("reopenMeasured");
  const pins = measuredReplaySearch(search, fromRunId);
  const tenant = actor?.tenant_id;
  const cell = actor?.cell_id;
  const user = actor?.user_id;
  const enabled = Boolean(
    pins && fromRunId && tenant && cell && user && authz.status === "ready",
  );
  const paper = useRunPaper(fromRunId ?? "", pins ?? "", undefined, enabled);
  const packet =
    enabled && !paper.isFetching && !paper.isError
      ? paper.data?.packet
      : undefined;
  const key = JSON.stringify([fromRunId, pins, tenant, cell, user, generation]);
  const [readback, setReadback] = useState<{
    key: string;
    source: Source | null;
  } | null>(null);
  const [choice, setChoice] = useState<Source | null>(null);
  useEffect(() => {
    setChoice(null);
    setReadback(null);
    if (!pins || !packet || !fromRunId || !tenant || !cell || !user) return;
    const expected = new URLSearchParams(pins);
    const record = packet.case_record;
    if (
      packet.run.run_id !== fromRunId ||
      Object.entries(packet.replay_pins).length !== 4 ||
      Object.entries(packet.replay_pins).some(
        ([name, value]) => expected.get(name) !== value,
      ) ||
      record.availability !== "candidate_capacity" ||
      record.measurement_basis.mode !== "declared_inputs_matched" ||
      record.measurement_basis.measured_input_count < 1 ||
      !record.data_snapshot_ref.manifest_profile_sha256
    ) {
      setReadback({ key, source: null });
      return;
    }
    const snapshotProfile = record.data_snapshot_ref.manifest_profile_sha256;
    const controller = new AbortController();
    void loadMeasuredFraming(
      record.framing_revision_ref,
      record.frame_scope_ref,
      { tenant_id: tenant, cell_id: cell, user_id: user },
      controller.signal,
    )
      .then((framing) => {
        if (
          controller.signal.aborted ||
          generation !== readAuthSessionGeneration()
        )
          return;
        setReadback({
          key,
          source: {
            runId: fromRunId,
            framing,
            snapshotId: record.data_snapshot_ref.artifact_id,
            snapshotProfile,
            handoff: record.capacity_handoff_ref,
          },
        });
      })
      .catch(() => {
        if (!controller.signal.aborted) setReadback({ key, source: null });
      });
    return () => controller.abort();
  }, [key, pins, packet, fromRunId, tenant, cell, user, generation]);

  const source = packet && readback?.key === key ? readback.source : null;
  const active =
    source && source === choice && !hasOtherFraming && matches(source, fields)
      ? source
      : null;
  useEffect(() => {
    if (choice && !active) setChoice(null);
  }, [active, choice]);

  return {
    requested,
    source,
    active,
    loading:
      enabled &&
      !paper.isError &&
      (paper.isFetching ||
        paper.isLoading ||
        Boolean(packet && readback?.key !== key)),
    choose() {
      if (
        !source ||
        hasOtherFraming ||
        generation !== readAuthSessionGeneration()
      )
        return null;
      setChoice(source);
      return source;
    },
    selectedFor(values: Fields) {
      if (
        !active ||
        generation !== readAuthSessionGeneration() ||
        !matches(active, values)
      )
        return null;
      return active;
    },
  };
}
