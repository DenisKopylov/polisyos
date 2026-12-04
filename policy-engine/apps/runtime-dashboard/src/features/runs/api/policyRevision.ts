import { runtimeApiClient } from "@/api/client";
import { createRuntimeApiError } from "@/api/http";
import type { components } from "@/api/types";
import { API_BASE_URL } from "@/shared/lib/constants";

export type PolicyRevision = components["schemas"]["PolicyRevisionRead"];
export type PolicyRevisionDocument =
  components["schemas"]["PolicyRevisionDocument"];
export type PolicyRevisionPreview =
  components["schemas"]["PolicyRevisionPreview"];
export type PolicyRevisionBranch =
  components["schemas"]["PolicyRevisionBranch"];
export type PolicyRevisionLocator =
  components["schemas"]["PolicyRevisionLocator"];
export type PolicyRevisionOfflineGrant =
  components["schemas"]["PolicyRevisionOfflineGrant"];
export type PolicyRevisionKeepDecision =
  components["schemas"]["PolicyRevisionKeepDecision"];
export type PolicyRevisionSubmission =
  components["schemas"]["PolicyRevisionSubmission"];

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
  body: PolicyRevisionSubmission,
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

function matchesLocator(
  left: PolicyRevisionLocator,
  right: PolicyRevisionLocator,
) {
  return (
    left.artifact_id === right.artifact_id &&
    left.manifest_profile_sha256 === right.manifest_profile_sha256
  );
}

export async function preparePolicyRevisionOffline(
  runId: string,
  base: PolicyRevisionLocator,
) {
  const { data, error, response } = await runtimeApiClient.POST(
    `${REVISION}/offline-grants`,
    {
      baseUrl: runtimeApiBaseUrl(),
      params: { path: { run_id: runId } },
      body: base,
    },
  );
  if (!data || !response.ok) {
    throw createRuntimeApiError(
      response,
      error,
      "Unable to prepare the offline grant",
    );
  }
  if (!matchesLocator(data.base, base)) {
    throw new TypeError("Offline grant differs from the requested edition");
  }
  return data;
}

export async function retainPolicyRevisionBranch(
  runId: string,
  body: PolicyRevisionSubmission,
) {
  const { data, error, response } = await runtimeApiClient.POST(
    `${REVISION}/branches`,
    { baseUrl: runtimeApiBaseUrl(), params: { path: { run_id: runId } }, body },
  );
  if (!data || !response.ok) {
    throw createRuntimeApiError(
      response,
      error,
      "Unable to retain the candidate",
    );
  }
  if (data.before.run_id !== runId || data.after.run_id !== runId) {
    throw new TypeError("Candidate differs from the requested run");
  }
  return data;
}

export async function readPolicyRevisionBranch(
  runId: string,
  selected: PolicyRevisionLocator,
) {
  const { data, error, response } = await runtimeApiClient.GET(
    `${REVISION}/branches`,
    {
      baseUrl: runtimeApiBaseUrl(),
      cache: "no-store",
      params: { path: { run_id: runId }, query: selected },
    },
  );
  if (!data || !response.ok) {
    throw createRuntimeApiError(
      response,
      error,
      "Unable to open the candidate",
    );
  }
  if (
    data.before.run_id !== runId ||
    data.after.run_id !== runId ||
    !matchesLocator(data.branch, selected)
  ) {
    throw new TypeError("Candidate differs from the requested run or locator");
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
