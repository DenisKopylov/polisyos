import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Clock } from "lucide-react";

import { useOptionalI18n } from "@/shared/i18n/LocaleProvider";
import { toIntlLocale } from "@/shared/i18n/locale";
import {
  formatTemporalAnnouncement,
  formatTemporalDate,
  type TemporalScope,
} from "@/shared/lib/domain/temporal";
import { useMaybeTemporalCursor } from "./TemporalRuntimeBridge";
import { Button } from "@polisyos/atlas-ui";
import { cn } from "@/shared/lib/utils";
import { TemporalCursorMarker } from "./TemporalCursorMarker";

type TemporalScrubberProps = {
  className?: string;
  labels?: Partial<Record<"now" | "slider" | "observed" | "simulated", string>>;
};

type TemporalCursor = NonNullable<ReturnType<typeof useMaybeTemporalCursor>>;

const HOUR = 60 * 60 * 1000;
const DAY = 24 * HOUR;
const WEEK = 7 * DAY;
const MONTH = 30 * DAY;
const COMMIT_DELAY_MS = 150;
const ANNOUNCE_DELAY_MS = 500;

export function TemporalScrubber(props: TemporalScrubberProps) {
  const cursor = useMaybeTemporalCursor();
  if (!cursor) {
    return null;
  }
  return <TemporalScrubberInner {...props} cursor={cursor} />;
}

function TemporalScrubberInner({
  className,
  cursor,
  labels,
}: TemporalScrubberProps & { cursor: TemporalCursor }) {
  const { locale, t } = useOptionalI18n();
  const latestLabel = labels?.now ?? t("common.latestValidTime");
  const sliderLabel = labels?.slider ?? t("common.temporalCursor");
  const intlLocale = toIntlLocale(locale);
  const [announcedScope, setAnnouncedScope] = useState<Pick<
    TemporalScope,
    "txAt" | "validAt"
  > | null>(null);
  const announcement = useMemo(
    () =>
      announcedScope
        ? formatTemporalAnnouncement(announcedScope, intlLocale)
        : "",
    [announcedScope, intlLocale],
  );
  const announceTimerRef = useRef<number | null>(null);
  const commitTimerRef = useRef<number | null>(null);
  const frameRef = useRef<number | null>(null);
  const pathname = globalThis.location?.pathname;

  useEffect(
    () => () => {
      if (commitTimerRef.current) {
        window.clearTimeout(commitTimerRef.current);
      }
      if (announceTimerRef.current) {
        window.clearTimeout(announceTimerRef.current);
      }
      if (frameRef.current) {
        window.cancelAnimationFrame(frameRef.current);
      }
    },
    [pathname],
  );

  const range = cursor?.range;
  const earliest = range?.earliest ? new Date(range.earliest).getTime() : null;
  const latest = range?.latest ? new Date(range.latest).getTime() : null;
  const effectiveValidAt =
    cursor.effectiveScope?.validAt ?? range.latest ?? null;
  const effectiveTxAt = cursor.effectiveScope?.txAt ?? null;
  const value = Date.parse(effectiveValidAt ?? "");
  const hasUsableRange =
    cursor !== null &&
    earliest !== null &&
    latest !== null &&
    Number.isFinite(value) &&
    Number.isFinite(earliest) &&
    Number.isFinite(latest) &&
    latest > earliest;

  const coordinates = useMemo(() => {
    const times = new Set<number>();
    if (earliest !== null && latest !== null) {
      for (const point of cursor.eventPoints) {
        const at = Date.parse(point.validAt ?? "");
        if (at >= earliest && at <= latest) times.add(at);
      }
    }
    return [...times].sort((a, b) => a - b);
  }, [cursor.eventPoints, earliest, latest]);

  const markerPosition = useMemo(() => {
    if (!hasUsableRange || earliest === null || latest === null) {
      return 1;
    }
    return (value - earliest) / (latest - earliest);
  }, [earliest, hasUsableRange, latest, value]);

  const announce = useCallback(
    (validAt: string, txAt: string | null | undefined) => {
      if (announceTimerRef.current) {
        window.clearTimeout(announceTimerRef.current);
      }
      announceTimerRef.current = window.setTimeout(() => {
        setAnnouncedScope({ txAt, validAt });
      }, ANNOUNCE_DELAY_MS);
    },
    [],
  );

  const commitValue = useCallback(
    (nextValue: number, direction = 0) => {
      if (
        !hasUsableRange ||
        earliest === null ||
        latest === null ||
        globalThis.location?.pathname !== pathname
      ) {
        return;
      }
      if (frameRef.current !== null) {
        window.cancelAnimationFrame(frameRef.current);
        frameRef.current = null;
      }
      const validAt = nearestValidTime(
        Math.min(Math.max(nextValue, earliest), latest),
        coordinates,
        value,
        direction,
      );
      if (direction && Date.parse(validAt) === value) return;
      const nextScope = {
        ...(cursor.effectiveScope ?? {}),
        txAt: effectiveTxAt,
        validAt,
      };
      cursor.setPreviewScope(nextScope);
      if (commitTimerRef.current) {
        window.clearTimeout(commitTimerRef.current);
      }
      commitTimerRef.current = window.setTimeout(() => {
        if (globalThis.location?.pathname !== pathname) return;
        cursor.commitScope(nextScope);
        announce(validAt, nextScope.txAt);
      }, COMMIT_DELAY_MS);
    },
    [
      announce,
      coordinates,
      value,
      cursor,
      earliest,
      effectiveTxAt,
      hasUsableRange,
      latest,
      pathname,
    ],
  );

  const schedulePreview = useCallback(
    (nextValue: number) => {
      if (frameRef.current) {
        window.cancelAnimationFrame(frameRef.current);
      }
      frameRef.current = window.requestAnimationFrame(() => {
        commitValue(nextValue);
      });
    },
    [commitValue],
  );

  const handleKeyDown = useCallback(
    (event: React.KeyboardEvent<HTMLInputElement>) => {
      if (!cursor || !hasUsableRange || earliest === null || latest === null) {
        return;
      }
      let amount = 0;
      if (event.key === "ArrowDown") {
        amount = coordinates.length
          ? -1
          : -continuousStep(HOUR, latest - earliest);
      } else if (event.key === "ArrowUp") {
        amount = coordinates.length
          ? 1
          : continuousStep(HOUR, latest - earliest);
      } else if (event.key === "ArrowLeft") {
        amount = event.altKey
          ? -HOUR
          : event.shiftKey
            ? -WEEK
            : coordinates.length
              ? -1
              : -continuousStep(DAY, latest - earliest);
      } else if (event.key === "ArrowRight") {
        amount = event.altKey
          ? HOUR
          : event.shiftKey
            ? WEEK
            : coordinates.length
              ? 1
              : continuousStep(DAY, latest - earliest);
      } else if (event.key === "PageUp") {
        amount = MONTH;
      } else if (event.key === "PageDown") {
        amount = -MONTH;
      } else if (event.key === "Home") {
        event.preventDefault();
        commitValue(earliest);
        return;
      } else if (event.key === "End" || event.key.toLowerCase() === "n") {
        event.preventDefault();
        commitValue(latest);
        return;
      } else {
        return;
      }
      event.preventDefault();
      commitValue(value + amount, Math.sign(amount));
    },
    [
      commitValue,
      coordinates.length,
      cursor,
      earliest,
      hasUsableRange,
      latest,
      value,
    ],
  );

  if (!hasUsableRange || earliest === null || latest === null) {
    return null;
  }

  const valueText = formatTemporalAnnouncement(
    {
      txAt: effectiveTxAt,
      validAt: effectiveValidAt,
    },
    intlLocale,
  );

  return (
    <div
      className={cn("temporal-scrubber flex h-8 items-center gap-3", className)}
      data-testid="temporal-scrubber"
    >
      <div className="relative min-w-0 flex-1">
        <div
          aria-hidden="true"
          className="pointer-events-none absolute inset-x-0 top-1/2 h-px bg-[var(--line)]"
        />
        <ValidityTicks
          times={coordinates}
          earliest={earliest}
          latest={latest}
        />
        <input
          aria-label={sliderLabel}
          aria-valuemax={latest}
          aria-valuemin={earliest}
          aria-valuenow={value}
          aria-valuetext={valueText}
          className="relative z-10 h-8 w-full cursor-pointer appearance-none bg-transparent"
          max={latest}
          min={earliest}
          onChange={(event) =>
            schedulePreview(Number(event.currentTarget.value))
          }
          onKeyDown={handleKeyDown}
          step="any"
          type="range"
          value={Math.min(Math.max(value, earliest), latest)}
        />
        <TemporalCursorMarker position={markerPosition} />
      </div>
      <Button
        aria-label={latestLabel}
        leading={<Clock aria-hidden="true" size={14} />}
        onClick={() => commitValue(latest)}
        size="sm"
        type="button"
        variant="ghost"
      >
        {latestLabel}
      </Button>
      <span aria-atomic="true" aria-live="polite" className="sr-only">
        {announcement}
      </span>
      <span className="text-muted hidden min-w-[9rem] text-right font-mono text-[11px] md:block">
        {formatTemporalDate(effectiveValidAt, intlLocale)}
      </span>
    </div>
  );
}

// The runtime supplies valid times, not an observed/simulated boundary.
// Merge ticks only for drawing. Every distinct event remains selectable.
function ValidityTicks({
  times,
  earliest,
  latest,
}: {
  times: readonly number[];
  earliest: number;
  latest: number;
}) {
  const track = useRef<SVGSVGElement>(null);
  const [width, setWidth] = useState(0);
  useEffect(() => {
    const node = track.current;
    if (!node) return;
    function measure() {
      if (node) setWidth(Math.floor(node.getBoundingClientRect().width));
    }
    measure();
    if (typeof ResizeObserver === "undefined") {
      window.addEventListener("resize", measure);
      return () => window.removeEventListener("resize", measure);
    }
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  const path = useMemo(() => {
    if (width <= 0) return "";
    const ticks: string[] = [];
    let previous = -1;
    for (const time of times) {
      const x = Math.round(
        ((time - earliest) / (latest - earliest)) * (width - 1),
      );
      if (x !== previous) ticks.push("M" + String(x + 0.5) + " 0v8");
      previous = x;
    }
    return ticks.join(" ");
  }, [times, earliest, latest, width]);
  return (
    <svg
      aria-hidden="true"
      data-testid="validity-ticks"
      ref={track}
      viewBox={width > 0 ? "0 0 " + String(width) + " 8" : undefined}
      preserveAspectRatio="none"
      className="text-muted-foreground pointer-events-none absolute inset-x-0 top-1/2 h-2 w-full -translate-y-1/2"
    >
      {path ? (
        <path data-testid="validity-tick-path" d={path} stroke="currentColor" />
      ) : null}
    </svg>
  );
}

function nearestValidTime(
  target: number,
  points: readonly number[],
  current: number,
  direction: number,
) {
  if (points.length === 0) return new Date(target).toISOString();
  let lo = 0;
  let hi = points.length;
  while (lo < hi) {
    const middle = Math.floor((lo + hi) / 2);
    if (points[middle]! < target) lo = middle + 1;
    else hi = middle;
  }
  const before = points[lo - 1];
  const after = points[lo];
  let selected =
    before !== undefined &&
    (after === undefined || target - before <= after - target)
      ? before
      : after!;
  if (direction > 0 && selected <= current) selected = after ?? current;
  if (direction < 0 && selected >= current) selected = before ?? current;
  return new Date(selected).toISOString();
}

function continuousStep(standardStep: number, rangeDuration: number) {
  return Math.min(standardStep, Math.max(1, Math.floor(rangeDuration / 3)));
}
