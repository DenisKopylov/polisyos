export const ARTIFACT_CONTENT_MIN_BYTES = 1024;
export const ARTIFACT_CONTENT_MAX_BYTES = 2_000_000;
export const ARTIFACT_LINEAGE_MAX_DEPTH = 256;
export const ARTIFACT_LINEAGE_MAX_NODES = 20_000;

/** @param {unknown} value @returns {value is Record<string, unknown>} */
function isRecord(value) {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * Accept one finite integer inside the API's advertised query bounds.
 * @param {number} value
 * @param {number} minimum
 * @param {number} maximum
 * @returns {number | null}
 */
export function boundedInteger(value, minimum, maximum) {
  return Number.isSafeInteger(value) && value >= minimum && value <= maximum
    ? value
    : null;
}

/**
 * Describe preview completeness from fields returned by Runtime API v1.
 * @param {unknown} payload
 * @returns {string}
 */
export function describeArtifactContent(payload) {
  const artifact =
    isRecord(payload) && isRecord(payload.artifact) ? payload.artifact : null;
  if (!artifact || typeof artifact.truncated !== "boolean") {
    return "The API response does not report whether this content preview is truncated.";
  }

  const byteCount = Number.isSafeInteger(artifact.size_bytes)
    ? `${artifact.size_bytes} bytes`
    : "an unreported size";
  if (!artifact.truncated) {
    return `The API reports a complete content preview (${byteCount}).`;
  }

  const maxBytes = Number.isSafeInteger(artifact.max_bytes)
    ? `limited to ${artifact.max_bytes} bytes`
    : "limited by the API";
  return `The API reports a truncated content preview (${maxBytes}, artifact size ${byteCount}). Increase Preview bytes and load it again to inspect a larger preview.`;
}

/**
 * Describe lineage completeness and the request bounds used for the response.
 * @param {unknown} payload
 * @param {{ maxDepth: number; maxNodes: number }} request
 * @returns {string}
 */
export function describeArtifactLineage(payload, request) {
  const lineage =
    isRecord(payload) && isRecord(payload.lineage) ? payload.lineage : null;
  if (!lineage || typeof lineage.is_complete !== "boolean") {
    return `Requested depth ${request.maxDepth} and node cap ${request.maxNodes}. The API response does not report whether lineage is complete.`;
  }

  const returnedNodes = Array.isArray(lineage.nodes) ? lineage.nodes.length : 0;
  const totalNodes = Number.isSafeInteger(lineage.total_nodes)
    ? lineage.total_nodes
    : null;
  const nodeCount =
    totalNodes === null
      ? `${returnedNodes} nodes returned`
      : `${returnedNodes} nodes returned, API reports ${totalNodes} total nodes`;
  const completeness = lineage.is_complete ? "complete" : "incomplete";
  return `Requested depth ${request.maxDepth} and node cap ${request.maxNodes}. The API marks this lineage ${completeness} (${nodeCount}).`;
}
