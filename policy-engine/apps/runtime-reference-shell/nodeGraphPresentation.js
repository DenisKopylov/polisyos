/**
 * Show only the observed time. Legacy duration_ms defaults to zero.
 * @param {{observed_duration_ms?: unknown, duration_ms?: unknown}} node
 * @returns {string}
 */
export function formatNodeDuration(node) {
  const durationMs = node.observed_duration_ms;
  if (durationMs === undefined || durationMs === null) {
    return "duration=not reported";
  }
  if (
    typeof durationMs !== "number" ||
    !Number.isSafeInteger(durationMs) ||
    durationMs < 0
  ) {
    return "duration=unavailable";
  }
  return `duration=${durationMs}ms`;
}
