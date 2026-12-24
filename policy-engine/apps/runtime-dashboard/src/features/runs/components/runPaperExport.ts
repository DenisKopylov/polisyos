import {
  renderRunPaperStatusMarkdown,
  type RunPaperStatusProjection,
} from "@/features/runs/domain/runPaperStatusProjection";

/** Download the exact response bytes that supplied the run paper document. */
export function downloadRunPaperPacket(
  runId: string,
  rawPacketBytes: Uint8Array,
) {
  const packetBuffer = new Uint8Array(rawPacketBytes).buffer;
  const blob = new Blob([packetBuffer], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.download = `policyos-run-${runId}-paper.json`;
  link.href = url;
  link.click();
  URL.revokeObjectURL(url);
}

/** Download the status and evidence view derived from the displayed packet. */
export function downloadRunPaperStatusMarkdown(
  runId: string,
  projection: RunPaperStatusProjection,
) {
  const blob = new Blob([renderRunPaperStatusMarkdown(projection)], {
    type: "text/markdown;charset=utf-8",
  });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.download =
    "policyos-run-" + runId.replace(/[^A-Za-z0-9._-]+/gu, "_") + "-status.md";
  link.href = url;
  link.click();
  URL.revokeObjectURL(url);
}
