import { useOptionalI18n } from "@/shared/i18n/LocaleProvider";
import {
  authorityStatusBadgeProps,
  issueLegalReviewPresentation,
} from "@/shared/ui/AuthorityStatusPresentation";
import { Badge } from "@polisyos/atlas-ui";

import type { BureaucraticTemplateRef } from "./ast/bureaucratic-document-ast";

type BureaucraticTemplateBadgeProps = {
  template: BureaucraticTemplateRef;
};

export function BureaucraticTemplateBadge({
  template,
}: BureaucraticTemplateBadgeProps) {
  const { t } = useOptionalI18n();
  const legalReview = issueLegalReviewPresentation(
    template.legal_review_status,
  );
  const legalReviewLabels = {
    approved: t("pages.artifacts.bureaucratic.templateReviewStatus.approved"),
    pending_external_review: t(
      "pages.artifacts.bureaucratic.templateReviewStatus.pending_external_review",
    ),
    rejected: t("pages.artifacts.bureaucratic.templateReviewStatus.rejected"),
  };
  const legalReviewRecognized = Object.hasOwn(
    legalReviewLabels,
    template.legal_review_status,
  );
  const legalReviewLabel = legalReviewRecognized
    ? legalReviewLabels[template.legal_review_status]
    : t("pages.artifacts.bureaucratic.templateReviewStatus.unrecognized") +
      ": " +
      template.legal_review_status;
  return (
    <div className="flex flex-wrap items-center gap-2 text-xs">
      <Badge {...authorityStatusBadgeProps(legalReview)}>{template.id}</Badge>
      <span className="text-muted font-mono">
        {t("pages.artifacts.bureaucratic.templateVersion", {
          version: template.version,
        })}
      </span>
      <div className="flex flex-col gap-1">
        <span
          className="text-muted"
          data-raw-status={template.legal_review_status}
          data-status-recognition={
            legalReviewRecognized ? "recognized" : "unrecognized"
          }
        >
          {t("pages.artifacts.bureaucratic.templateReviewStatusLabel")}:{" "}
          {legalReviewLabel}
        </span>
        <span
          className="text-muted"
          data-review-currentness="not_established"
          data-testid="template-review-currentness"
        >
          {t("pages.artifacts.bureaucratic.templateReviewCurrentness")}:{" "}
          {t("epochChrome.status.not_established")}
        </span>
      </div>
    </div>
  );
}
