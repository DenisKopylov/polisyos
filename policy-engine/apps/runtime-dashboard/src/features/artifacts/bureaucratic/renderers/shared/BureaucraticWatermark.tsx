import { ShieldAlert } from "lucide-react";

import { useOptionalI18n } from "@/shared/i18n/LocaleProvider";

import { cn } from "@/shared/lib/utils";

import { BUREAUCRATIC_WATERMARK } from "./bureaucratic-tokens";

type BureaucraticWatermarkProps = {
  documentStatus: "draft" | "signed_external" | "archived";
  watermark: string;
  className?: string;
};

export function BureaucraticWatermark({
  documentStatus,
  watermark,
  className,
}: BureaucraticWatermarkProps) {
  const { t } = useOptionalI18n();
  const canonicalDraft =
    documentStatus === "draft" && watermark === BUREAUCRATIC_WATERMARK;
  const visibleWatermark = canonicalDraft
    ? t("pages.artifacts.bureaucratic.draftNotice")
    : watermark;
  return (
    <div
      className={cn(
        "border-warning/40 bg-warning/10 text-warning flex items-center gap-2 rounded-md border px-3 py-2 text-sm font-semibold print:border-black print:bg-transparent print:text-black",
        className,
      )}
      role="note"
      aria-label={visibleWatermark}
      data-raw-watermark={watermark}
      data-watermark-presentation={canonicalDraft ? "localized" : "raw"}
    >
      <ShieldAlert className="size-4" aria-hidden="true" />
      <span>{visibleWatermark}</span>
    </div>
  );
}
