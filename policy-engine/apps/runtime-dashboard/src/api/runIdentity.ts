import type { QueryFunctionContext } from "@tanstack/react-query";

/** Only strict run-details observations can resolve a route selector to a Core run. */
export function coreRunIdFromDetails(
  run:
    | {
        source_kind?: string | null | undefined;
        run_id?: string | null | undefined;
      }
    | null
    | undefined,
): string | undefined {
  return run?.source_kind === "core_run" &&
    typeof run.run_id === "string" &&
    run.run_id.trim().length > 0 &&
    run.run_id.trim() === run.run_id
    ? run.run_id
    : undefined;
}

/** Child responses belong to one already resolved run, never a mutable selector. */
export function requireSelectedRun(runId: string, observedRunId: string) {
  if (!runId || runId.trim() !== runId || observedRunId !== runId) {
    throw new Error("Run response does not match the selected Core run");
  }
}

/** Withdraw invalidated observations for ordinary, Suspense and prefetched readers. */
export async function readRunObservation<T>(
  context: QueryFunctionContext,
  read: () => Promise<T>,
): Promise<T> {
  try {
    return await read();
  } catch (error) {
    // TanStack keeps data after a failed refresh. Do not let an aborted older
    // request clear the replacement observer's successful read.
    if (!context.signal.aborted) {
      const cached = context.client
        .getQueryCache()
        .find({ queryKey: context.queryKey, exact: true });
      if (cached?.state.data !== undefined) {
        cached.setState({
          data: undefined,
          dataUpdatedAt: 0,
          status: "pending",
        });
      }
    }
    throw error;
  }
}
