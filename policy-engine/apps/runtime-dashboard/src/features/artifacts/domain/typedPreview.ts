type ArtifactPreviewCarrier = {
  kind?: string | null;
  preview?: unknown;
  decision_packet_preview?: Record<string, unknown> | null;
};

function isDecisionPacketKind(kind: string | null | undefined) {
  return kind === "scientist.decision_packet" || kind === "decision_packet";
}

export function resolveArtifactPreviewPayload(
  artifact: ArtifactPreviewCarrier | null | undefined,
): unknown {
  if (!artifact) {
    return null;
  }

  if (isDecisionPacketKind(artifact.kind)) {
    const typed = artifact.decision_packet_preview;
    const payload = typed ?? artifact.preview;
    if (
      typed?.causal_projection_status !== "reconciled" &&
      typed?.causal_projection_status !== "legacy_default" &&
      typeof payload === "object" &&
      payload !== null &&
      "causal" in payload
    ) {
      return { ...payload, causal: null };
    }

    return payload ?? null;
  }

  return artifact.preview ?? null;
}
