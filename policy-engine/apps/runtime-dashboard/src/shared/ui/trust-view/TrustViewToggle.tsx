import { ShieldCheck } from "lucide-react";

import { useI18n } from "@/shared/i18n/LocaleProvider";
import { cn } from "@/shared/lib/utils";

import { useMaybeTrustView } from "./TrustViewBridge";

type TrustViewToggleProps = {
  className?: string;
};

export function TrustViewToggle({ className }: TrustViewToggleProps) {
  const trustView = useMaybeTrustView();
  const { t } = useI18n();
  if (!trustView) {
    return null;
  }
  const { cycleMode, mode } = trustView;
  const modeLabel = {
    off: t("shared.ui.trustView.mode.off"),
    compact: t("shared.ui.trustView.mode.compact"),
    expanded: t("shared.ui.trustView.mode.expanded"),
  }[mode];
  return (
    <button
      type="button"
      className={cn("trust-view-toggle", className)}
      aria-label={t("shared.ui.trustView.toggleAria", {
        mode: modeLabel,
      })}
      aria-pressed={mode !== "off"}
      data-mode={mode}
      onClick={cycleMode}
    >
      <ShieldCheck className="size-4" aria-hidden="true" />
      <span>{t("shared.ui.trustView.toggleLabel", { mode: modeLabel })}</span>
    </button>
  );
}
