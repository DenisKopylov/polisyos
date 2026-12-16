import { Badge, type BadgeTone } from "@polisyos/atlas-ui";

import { useI18n } from "@/shared/i18n/LocaleProvider";
import { cn } from "@/shared/lib/utils";

import type { DecisionGradePresentation } from "./decisionGradePresentation";

type DecisionGradeBadgeProps = {
  presentation: DecisionGradePresentation;
  kind?: BadgeTone;
  className?: string;
};

/** Renders a recognized decision grade or a clearly sourced unknown value. */
export function DecisionGradeBadge({
  presentation,
  kind = "outline",
  className,
}: DecisionGradeBadgeProps) {
  const { t } = useI18n();
  const label = presentation.ownerLabel ?? t("common.unknownDecisionGrade");
  const source =
    presentation.classification === "unrecognized"
      ? t("common.decisionGradeSource")
      : null;

  return (
    <span
      aria-label={source ? [label, source].join(". ") : undefined}
      className={cn("inline-flex items-center", className)}
      data-decision-grade-presentation={presentation.classification}
      data-owner-decision-grade={
        presentation.ownerLabel ?? presentation.diagnosticValue ?? undefined
      }
      role={source ? "group" : undefined}
    >
      <Badge
        aria-hidden={source ? true : undefined}
        data-kind={kind}
        kind={kind}
      >
        {label}
      </Badge>
      {source ? (
        <>
          <span aria-hidden="true">. </span>
          <span aria-hidden="true" className="text-muted text-xs">
            {source}
          </span>
        </>
      ) : null}
    </span>
  );
}
