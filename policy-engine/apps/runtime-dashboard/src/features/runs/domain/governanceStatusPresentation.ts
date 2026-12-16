import type { MessageValues } from "@/shared/i18n/messages/icu-messages";
import type { GovernanceBlockerProjection } from "@/shared/lib/domain/governance";

type Translate = (path: string, values?: MessageValues) => string;

export function governanceBlockerStatusMessage(
  projection: GovernanceBlockerProjection,
  t: Translate,
): string {
  if (projection.state === "no_blockers_reported") {
    return t("panels.governance.blockerStatus.noBlockersReported");
  }

  if (projection.state === "blocked" && projection.blockerCount !== null) {
    return projection.source === "packet_fallback"
      ? t("panels.governance.blockerStatus.blockedFromPacket", {
          count: projection.blockerCount,
        })
      : t("panels.governance.blockerStatus.blocked", {
          count: projection.blockerCount,
        });
  }

  if (projection.source === "unavailable") {
    return t("panels.governance.blockerStatus.reportUnavailable");
  }
  if (projection.source === "packet_fallback") {
    return t("panels.governance.blockerStatus.packetCountNotReported");
  }
  return t("panels.governance.blockerStatus.countNotReported");
}
