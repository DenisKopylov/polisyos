import type { ProblemFramingSelectionPointer } from "../types";

type ContextualRequest = Readonly<{
  context?: Record<string, unknown> | null;
}>;

/** Bind one selected frame pointer to a launch request for server revalidation. */
export function bindProblemFramingSelection<Request extends ContextualRequest>(
  body: Request,
  selection: Pick<
    ProblemFramingSelectionPointer,
    "revisionRef" | "frameId" | "frameScopeRef"
  >,
): Request {
  const existingContext =
    typeof body.context === "object" &&
    body.context !== null &&
    !Array.isArray(body.context)
      ? body.context
      : {};
  return {
    ...body,
    context: {
      ...existingContext,
      policy_problem_framing: {
        revision_ref: selection.revisionRef,
        frame_id: selection.frameId,
        frame_scope_ref: selection.frameScopeRef,
      },
    },
  } as Request;
}
