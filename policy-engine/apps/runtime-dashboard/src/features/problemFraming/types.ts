import type { components } from "@/api/types";

export type ProblemFramingSelectionPointer = {
  caseId: string;
  revisionRef: {
    artifact_id: string;
    kind: string;
    manifest_profile_sha256: string;
    media_type: string;
  };
  frameId: string;
  frameScopeRef: string;
};

export type ProblemFramingReadback =
  components["schemas"]["ProblemFramingReadback"];

export function sameProblemFramingSelectionPointer(
  left: ProblemFramingSelectionPointer,
  right: ProblemFramingSelectionPointer,
): boolean {
  return (
    left.caseId === right.caseId &&
    left.frameId === right.frameId &&
    left.frameScopeRef === right.frameScopeRef &&
    left.revisionRef.artifact_id === right.revisionRef.artifact_id &&
    left.revisionRef.kind === right.revisionRef.kind &&
    left.revisionRef.media_type === right.revisionRef.media_type &&
    left.revisionRef.manifest_profile_sha256 ===
      right.revisionRef.manifest_profile_sha256
  );
}
