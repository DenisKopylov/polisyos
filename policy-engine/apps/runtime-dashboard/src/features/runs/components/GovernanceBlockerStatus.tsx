import { useI18n } from "@/shared/i18n/LocaleProvider";
import { cn } from "@/shared/lib/utils";
import type { GovernanceBlockerProjection } from "@/shared/lib/domain/governance";

import { governanceBlockerStatusMessage } from "../domain/governanceStatusPresentation";

type GovernanceBlockerStatusProps = {
  className?: string;
  projection: GovernanceBlockerProjection;
};

export function GovernanceBlockerStatus({
  className,
  projection,
}: GovernanceBlockerStatusProps) {
  const { t } = useI18n();
  const message = governanceBlockerStatusMessage(projection, t);

  return (
    <p
      aria-atomic="true"
      aria-label={message}
      className={cn("text-sm", className)}
      data-governance-blocker-source={projection.source}
      data-governance-blocker-state={projection.state}
      role="status"
    >
      {message}
    </p>
  );
}
