import { governanceDebugQueryOptions } from "@/api/hooks/useGovernanceDebug";
import {
  capabilitySearchQueryOptions,
  createCapabilitySearchRequest,
} from "@/api/hooks/useCapabilitySearch";
import { runAgentsQueryOptions } from "@/api/hooks/useRunAgents";
import { runDetailsQueryOptions } from "@/api/hooks/useRunDetails";
import { runErrorsQueryOptions } from "@/api/hooks/useRunErrors";
import { runEvidenceContextQueryOptions } from "@/api/hooks/useRunEvidenceContext";
import { runLineageQueryOptions } from "@/api/hooks/useRunLineage";
import { runNodesQueryOptions } from "@/api/hooks/useRunNodes";
import { runTimelineQueryOptions } from "@/api/hooks/useRunTimeline";
import { runWorkflowQueryOptions } from "@/api/hooks/useRunWorkflow";
import { isRuntimeApiNotFound, isRuntimeApiRequestError } from "@/api/http";
import { queryClient } from "@/api/queryClient";
import { resolveRoutePrefetchEntry } from "@/app/routes/routeManifest";
import {
  buildBootstrapQueryOptions,
  type WorkspacePrefetchKey,
} from "@/app/workspaces";
import { parseEvidenceSearchParams } from "@/features/evidence";
import type { RunDetailTab } from "@/features/runs";

export type RunTabKey = RunDetailTab;
type RunTabQueryOptions =
  | ReturnType<typeof capabilitySearchQueryOptions>
  | ReturnType<typeof governanceDebugQueryOptions>
  | ReturnType<typeof runAgentsQueryOptions>
  | ReturnType<typeof runDetailsQueryOptions>
  | ReturnType<typeof runErrorsQueryOptions>
  | ReturnType<typeof runEvidenceContextQueryOptions>
  | ReturnType<typeof runLineageQueryOptions>
  | ReturnType<typeof runNodesQueryOptions>
  | ReturnType<typeof runTimelineQueryOptions>
  | ReturnType<typeof runWorkflowQueryOptions>;

const RUN_DETAIL_BOOTSTRAP_ATTEMPTS = 8;

type RouteQueryOptions =
  | RunTabQueryOptions
  | ReturnType<typeof buildBootstrapQueryOptions>;

function ensureQueryData(options: RouteQueryOptions) {
  return queryClient.ensureQueryData(options as never);
}

function isLineageQuery(options: RunTabQueryOptions) {
  return options.queryKey.some((part) => part === "lineage");
}

async function ensureOptionalLineageQueryData(options: RunTabQueryOptions) {
  try {
    return await ensureQueryData(options);
  } catch (error) {
    if (
      isRuntimeApiRequestError(error) &&
      error.status === 409 &&
      error.code === "authority_surface_admission_blocked"
    ) {
      // Keep the query's error state in React Query so the lineage panel can
      // show the typed admission limitation; only the workflow route is optional.
      return undefined;
    }
    throw error;
  }
}

function sleep(ms: number) {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

function createRunTabQueries(
  runId: string,
): Record<RunTabKey, RunTabQueryOptions[]> {
  return {
    agents: [runAgentsQueryOptions(runId)],
    artifacts: [],
    causal: [],
    debug: [
      runErrorsQueryOptions(runId),
      runNodesQueryOptions(runId),
      runTimelineQueryOptions(runId),
    ],
    evidence: [runEvidenceContextQueryOptions(runId)],
    governance: [governanceDebugQueryOptions(runId)],
    overview: [
      runAgentsQueryOptions(runId),
      governanceDebugQueryOptions(runId),
      runEvidenceContextQueryOptions(runId),
      runTimelineQueryOptions(runId),
    ],
    workflow: [runWorkflowQueryOptions(runId), runLineageQueryOptions(runId)],
  };
}

function resolveUrl(input: string | URL) {
  if (input instanceof URL) {
    return input;
  }

  const base =
    typeof window === "undefined"
      ? "http://localhost"
      : window.location.origin || "http://localhost";
  return new URL(input, base);
}

export async function primeWorkspace(
  workspacePrefetchKeys: WorkspacePrefetchKey[],
) {
  const queries = workspacePrefetchKeys.map((key) =>
    buildBootstrapQueryOptions(key),
  );
  await Promise.all(queries.map((options) => ensureQueryData(options)));
  return null;
}

export async function ensureRunDetailReady(runId: string) {
  for (let attempt = 0; attempt < RUN_DETAIL_BOOTSTRAP_ATTEMPTS; attempt += 1) {
    try {
      await ensureQueryData(runDetailsQueryOptions(runId));
      return true;
    } catch (error) {
      const isBootstrap404 = isRuntimeApiNotFound(error);
      if (!isBootstrap404 || attempt === RUN_DETAIL_BOOTSTRAP_ATTEMPTS - 1) {
        if (!isBootstrap404) {
          throw error instanceof Error ? error : new Error(String(error));
        }
        return false;
      }
      await sleep(Math.min(300 * 2 ** attempt, 2_000));
    }
  }

  return false;
}

export async function primeRunDetail(runId: string) {
  const [, runBootstrapPending] = await Promise.all([
    ensureQueryData(buildBootstrapQueryOptions("capabilities")),
    ensureRunDetailReady(runId).then((ready) => !ready),
  ]);

  return { runBootstrapPending, runId };
}

export async function primeRunTab(runId: string, tabKey: RunTabKey) {
  const runReady = await ensureRunDetailReady(runId);
  const tabQueries = createRunTabQueries(runId);

  if (runReady) {
    const queries = tabQueries[tabKey];
    const optionalLineageQuery =
      tabKey === "workflow" ? queries.find(isLineageQuery) : undefined;
    const requiredQueries = optionalLineageQuery
      ? queries.filter((options) => options !== optionalLineageQuery)
      : queries;

    await Promise.all([
      ...requiredQueries.map((options) => ensureQueryData(options)),
      ...(optionalLineageQuery
        ? [ensureOptionalLineageQueryData(optionalLineageQuery)]
        : []),
    ]);
  }

  return { runBootstrapPending: !runReady, runId, tabKey };
}

type EvidenceWorkspaceRead = "navigation" | "prefetch";

async function readEvidenceQuery(
  options: RouteQueryOptions,
  mode: EvidenceWorkspaceRead,
  allowUnavailable = false,
) {
  if (mode === "prefetch") {
    return ensureQueryData(options);
  }
  try {
    // A cached success cannot establish access or availability for this entry.
    return await queryClient.fetchQuery({ ...options, staleTime: 0 } as never);
  } catch (error) {
    if (
      allowUnavailable &&
      isRuntimeApiRequestError(error) &&
      (error.status === 404 || error.status === 503)
    ) {
      // The mounted panel observes the query's original typed error.
      return undefined;
    }
    throw error;
  }
}

export async function primeEvidenceWorkspace(
  urlLike: string | URL,
  mode: EvidenceWorkspaceRead = "prefetch",
) {
  const search = parseEvidenceSearchParams(resolveUrl(urlLike));
  const workspacePrefetchKeys =
    resolveRoutePrefetchEntry("/evidence")?.entry.handle.prefetch ?? [];
  await Promise.all(
    workspacePrefetchKeys.map((key) =>
      readEvidenceQuery(
        buildBootstrapQueryOptions(key),
        mode,
        key === "connectors" || key === "dataIndexStats",
      ),
    ),
  );
  await readEvidenceQuery(
    capabilitySearchQueryOptions(
      createCapabilitySearchRequest(
        search.capability ?? "evidence",
        "evidence-capability-discovery",
      ),
    ),
    mode,
    true,
  );
  if (search.runId) {
    await readEvidenceQuery(runEvidenceContextQueryOptions(search.runId), mode);
  }
  return search;
}

async function primeCapabilityDiscoveryWorkspace(pathname: string) {
  const resolved = resolveRoutePrefetchEntry(pathname);
  await primeWorkspace(resolved?.entry.handle.prefetch ?? []);
  await ensureQueryData(
    capabilitySearchQueryOptions(
      createCapabilitySearchRequest(
        pathname === "/platform" ? "" : "evidence",
        `${pathname.slice(1) || "dashboard"}-capability-discovery`,
      ),
    ),
  );
}

export async function prefetchRouteHref(href: string) {
  const url = resolveUrl(href);
  const resolved = resolveRoutePrefetchEntry(url.pathname);

  if (!resolved) {
    return;
  }

  if (resolved.entry.kind === "workspace") {
    if (resolved.entry.handle.prefetch?.length) {
      await primeWorkspace(resolved.entry.handle.prefetch);
    }
    return;
  }

  if (resolved.entry.kind === "capabilityDiscovery") {
    if (resolved.entry.pattern === "/evidence") {
      await primeEvidenceWorkspace(url);
      return;
    }
    await primeCapabilityDiscoveryWorkspace(url.pathname);
    return;
  }

  if (resolved.entry.kind === "evidence") {
    await primeEvidenceWorkspace(url);
    return;
  }

  if (resolved.entry.kind === "runPaper") {
    // Review authorization must settle before the sole paper query mounts.
    return;
  }

  if (resolved.entry.kind === "caseInspection") {
    // Review authorization must settle before case authority is requested.
    return;
  }

  if (resolved.entry.kind === "runDeck" && resolved.params.runId) {
    await primeRunDetail(resolved.params.runId);
    return;
  }

  if (
    resolved.entry.kind === "runTab" &&
    resolved.params.runId &&
    resolved.params.tab
  ) {
    const tabKey = resolved.params.tab as RunTabKey;
    await Promise.all([
      primeRunDetail(resolved.params.runId),
      primeRunTab(resolved.params.runId, tabKey),
    ]);
  }
}
