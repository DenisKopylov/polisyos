import { runtimeApiClient } from "@/api/client";
import { createRuntimeApiError } from "@/api/http";
import type { components } from "@/api/types";
import { API_BASE_URL } from "@/shared/lib/constants";

export type PolicyRevision = components["schemas"]["PolicyRevisionRead"];
export type PolicyRevisionDocument =
  components["schemas"]["PolicyRevisionDocument"];
export type PolicyRevisionPreview =
  components["schemas"]["PolicyRevisionPreview"];
type RevisionSubmission = components["schemas"]["PolicyRevisionSubmission"];

const REVISION = "/api/v1/control/policy-revisions/{run_id}";

function runtimeApiBaseUrl() {
  const origin =
    typeof window === "undefined" ? "http://localhost" : window.location.origin;
  return API_BASE_URL ? new URL(API_BASE_URL, origin).toString() : origin;
}

export async function readPolicyRevision(runId: string, revision?: number) {
  const { data, error, response } = await runtimeApiClient.GET(REVISION, {
    baseUrl: runtimeApiBaseUrl(),
    cache: "no-store",
    params: { path: { run_id: runId }, query: { revision } },
  });
  if ([403, 404].includes(response.status)) return null;
  if (!data || !response.ok) {
    throw createRuntimeApiError(response, error, "Unable to read the edition");
  }
  if (
    data.document.run_id !== runId ||
    data.document.base_edition !== (revision ?? data.current_edition)
  ) {
    throw new TypeError(
      "Policy edition differs from the requested run or edition",
    );
  }
  return data;
}

export async function previewPolicyRevision(
  runId: string,
  body: RevisionSubmission,
) {
  const { data, error, response } = await runtimeApiClient.POST(
    `${REVISION}/preview`,
    { baseUrl: runtimeApiBaseUrl(), params: { path: { run_id: runId } }, body },
  );
  if (!data || !response.ok) {
    throw createRuntimeApiError(response, error, "Unable to review the change");
  }
  return data;
}

export async function confirmPolicyRevision(
  runId: string,
  body: PolicyRevisionPreview["preview"],
) {
  const { data, error, response } = await runtimeApiClient.POST(
    `${REVISION}/confirm`,
    { baseUrl: runtimeApiBaseUrl(), params: { path: { run_id: runId } }, body },
  );
  if (!data || !response.ok) {
    throw createRuntimeApiError(
      response,
      error,
      "Unable to confirm the edition",
    );
  }
  return data;
}
