import { cn } from "@/shared/lib/utils";
import { Glyph } from "@/shared/brand/Glyph";
import { readExplicitInstant } from "@/shared/lib/domain/temporal";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@polisyos/atlas-ui";

import type { DisputeSummary } from "./types";
import { uncertaintyTokens } from "./uncertainty-tokens";

type DisputedMarkerProps = {
  disputes?: DisputeSummary[];
  label?: string;
  className?: string;
};

function validDateOnly(value: string): string | null {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
  const parsed = new Date(`${value}T00:00:00.000Z`);
  return Number.isFinite(parsed.getTime()) &&
    parsed.toISOString().slice(0, 10) === value
    ? value
    : null;
}

function disputeSummary(disputes: DisputeSummary[]) {
  if (disputes.length === 0) {
    return "Disputed. Attribution details unavailable.";
  }
  return disputes
    .map((dispute) => {
      const who = dispute.who.trim() || "Unknown reviewer";
      const asOfValue = dispute.asOf
        ? (validDateOnly(dispute.asOf) ?? readExplicitInstant(dispute.asOf))
        : null;
      const asOf = asOfValue ? ` as of ${asOfValue}` : "";
      const source = dispute.source ? ` via ${dispute.source}` : "";
      const missingDate = asOfValue ? "" : " (review date unavailable)";
      return `${who}${asOf}${source}: ${dispute.why}${missingDate}`;
    })
    .join(" ");
}

export function DisputedMarker({
  disputes = [],
  label = "Disputed",
  className,
}: DisputedMarkerProps) {
  const summary = disputeSummary(disputes);

  return (
    <TooltipProvider delayDuration={120}>
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            className={cn(
              "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-semibold tracking-[0.14em] uppercase",
              className,
            )}
            style={{
              borderColor: uncertaintyTokens.disputed,
            }}
            aria-label={`${label}. ${summary}`}
          >
            <Glyph name="counterfactual" size={12} title={label} />
            <span style={{ color: uncertaintyTokens.disputed }}>{label}</span>
          </button>
        </TooltipTrigger>
        <TooltipContent side="top" className="max-w-72 space-y-1">
          <p
            className="font-semibold"
            style={{ color: uncertaintyTokens.disputed }}
          >
            {label}
          </p>
          <p className="leading-5">{summary}</p>
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}
