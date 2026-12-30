import {
  createContext,
  startTransition,
  useCallback,
  useContext,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type PropsWithChildren,
} from "react";

import { useI18n } from "@/shared/i18n/LocaleProvider";
import { toIntlLocale } from "@/shared/i18n/locale";
import {
  compareExplicitInstants,
  readExplicitInstant,
} from "@/shared/lib/domain/temporal";
import { cn } from "@/shared/lib/utils";

import { AuthorBadge } from "./AuthorBadge";
import {
  excerptText,
  type AuthoredTextAuthor,
  type AuthorshipHighlightMode,
} from "./author-registry";

type TimelineRegistration = {
  id: string;
  author: AuthoredTextAuthor | null;
  authorAgentVersion?: string;
  confidence?: number;
  reviewedByHuman?: boolean;
  sourceHref?: string;
  sourceRef?: string;
  text: string;
  timestamp?: string;
};

type TimelineEntry = TimelineRegistration & {
  order: number;
};

type AuthorshipContextValue = {
  highlightMode: AuthorshipHighlightMode;
  registerBlock: (entry: TimelineRegistration) => void;
  setHighlightMode: (mode: AuthorshipHighlightMode) => void;
  timelineEntries: TimelineRegistration[];
  trustDisplayMode: "compact" | "expanded" | "off";
  unregisterBlock: (id: string) => void;
};

const noop = () => undefined;

const DEFAULT_CONTEXT: AuthorshipContextValue = {
  highlightMode: "subtle",
  registerBlock: noop,
  setHighlightMode: noop,
  timelineEntries: [],
  trustDisplayMode: "off",
  unregisterBlock: noop,
};

const AuthorshipContext =
  createContext<AuthorshipContextValue>(DEFAULT_CONTEXT);

type AuthorshipProviderProps = PropsWithChildren<{
  defaultHighlightMode?: AuthorshipHighlightMode;
  highlightMode?: AuthorshipHighlightMode;
  onHighlightModeChange?: (mode: AuthorshipHighlightMode) => void;
  trustDisplayMode?: AuthorshipContextValue["trustDisplayMode"];
}>;

export function AuthorshipProvider({
  children,
  defaultHighlightMode = "subtle",
  highlightMode,
  onHighlightModeChange,
  trustDisplayMode,
}: AuthorshipProviderProps) {
  const parent = useContext(AuthorshipContext);
  const [internalMode, setInternalMode] =
    useState<AuthorshipHighlightMode>(defaultHighlightMode);
  const [entries, setEntries] = useState<Record<string, TimelineEntry>>({});
  const orderRef = useRef(0);

  const resolvedHighlightMode = highlightMode ?? internalMode;
  const resolvedTrustDisplayMode = trustDisplayMode ?? parent.trustDisplayMode;

  const registerBlock = useCallback((entry: TimelineRegistration) => {
    setEntries((current) => {
      const existing = current[entry.id];
      const nextOrder = existing?.order ?? orderRef.current++;
      const nextEntry = {
        ...entry,
        order: nextOrder,
      } satisfies TimelineEntry;

      if (existing && JSON.stringify(existing) === JSON.stringify(nextEntry)) {
        return current;
      }

      return {
        ...current,
        [entry.id]: nextEntry,
      };
    });
  }, []);

  const unregisterBlock = useCallback((id: string) => {
    setEntries((current) => {
      if (!(id in current)) {
        return current;
      }
      const { [id]: _removed, ...next } = current;
      return next;
    });
  }, []);

  const setHighlightMode = useCallback(
    (mode: AuthorshipHighlightMode) => {
      onHighlightModeChange?.(mode);
      if (highlightMode == null) {
        startTransition(() => setInternalMode(mode));
      }
    },
    [highlightMode, onHighlightModeChange],
  );

  const timelineEntries = useMemo(
    () =>
      Object.values(entries)
        .sort((left, right) => {
          const leftTimestamp = parseTimelineTimestamp(left.timestamp);
          const rightTimestamp = parseTimelineTimestamp(right.timestamp);
          if (leftTimestamp && rightTimestamp) {
            return compareExplicitInstants(leftTimestamp, rightTimestamp) ?? 0;
          }
          if (leftTimestamp) {
            return -1;
          }
          if (rightTimestamp) {
            return 1;
          }
          return left.order - right.order;
        })
        .map(({ order: _order, ...entry }) => entry),
    [entries],
  );

  const value = useMemo<AuthorshipContextValue>(
    () => ({
      highlightMode: resolvedHighlightMode,
      registerBlock,
      setHighlightMode,
      timelineEntries,
      trustDisplayMode: resolvedTrustDisplayMode,
      unregisterBlock,
    }),
    [
      registerBlock,
      resolvedHighlightMode,
      resolvedTrustDisplayMode,
      setHighlightMode,
      timelineEntries,
      unregisterBlock,
    ],
  );

  return (
    <AuthorshipContext.Provider value={value}>
      {children}
    </AuthorshipContext.Provider>
  );
}

export function useAuthorship() {
  return useContext(AuthorshipContext);
}

function parseTimelineTimestamp(timestamp?: string) {
  const explicitInstant = readExplicitInstant(timestamp);
  if (
    !explicitInstant ||
    compareExplicitInstants(explicitInstant, explicitInstant) === null
  ) {
    return null;
  }

  return explicitInstant;
}

type AuthorshipTimelineProps = {
  className?: string;
};

export function AuthorshipTimeline({ className }: AuthorshipTimelineProps) {
  const { highlightMode, timelineEntries } = useAuthorship();
  const { locale, t } = useI18n();
  const [expanded, setExpanded] = useState(false);
  const detailsId = useId();
  const timelineRef = useRef<HTMLElement>(null);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const hasTimeline =
    highlightMode === "prominent" && timelineEntries.length > 0;

  useEffect(() => {
    const timeline = timelineRef.current;
    if (!hasTimeline || !expanded || !timeline) return;

    function closeOnEscape(event: KeyboardEvent) {
      const toggle = toggleRef.current;
      if (
        event.key !== "Escape" ||
        !toggle ||
        window.getComputedStyle(toggle).display === "none"
      ) {
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      setExpanded(false);
      toggle.focus();
    }

    timeline.addEventListener("keydown", closeOnEscape);
    return () => timeline.removeEventListener("keydown", closeOnEscape);
  }, [expanded, hasTimeline]);

  if (!hasTimeline) {
    return null;
  }

  const title = t("shared.ui.authorshipTimeline.title");
  const formatter = new Intl.DateTimeFormat(toIntlLocale(locale), {
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    month: "short",
    timeZoneName: "short",
    year: "numeric",
  });

  return (
    <aside
      className={cn(
        "border-line bg-panel/90 w-full rounded-[28px] border p-4 xl:sticky xl:top-20 xl:w-80 xl:self-start",
        className,
      )}
      aria-label={title}
      data-testid="authorship-timeline"
      ref={timelineRef}
    >
      <button
        ref={toggleRef}
        type="button"
        aria-expanded={expanded}
        aria-controls={detailsId}
        className="text-sm font-semibold underline decoration-dotted underline-offset-2 xl:hidden"
        onClick={() => setExpanded((current) => !current)}
      >
        {t(
          expanded
            ? "shared.ui.authorshipTimeline.hide"
            : "shared.ui.authorshipTimeline.show",
        )}
      </button>
      <div
        id={detailsId}
        className={cn("space-y-4 pt-4 xl:pt-0", !expanded && "hidden xl:block")}
      >
        <div>
          <p className="eyebrow">{title}</p>
          <h4 className="text-lg font-semibold">
            {t("shared.ui.authorshipTimeline.heading")}
          </h4>
        </div>
        <ol className="space-y-3">
          {timelineEntries.map((entry) => {
            const explicitTimestamp = parseTimelineTimestamp(entry.timestamp);

            return (
              <li
                key={entry.id}
                className="bg-surface/75 border-line rounded-2xl border p-3"
              >
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <AuthorBadge
                    author={entry.author}
                    authorAgentVersion={entry.authorAgentVersion}
                    reviewedByHuman={entry.reviewedByHuman}
                    sourceHref={entry.sourceHref}
                    sourceRef={entry.sourceRef}
                  />
                  {explicitTimestamp ? (
                    <time
                      dateTime={explicitTimestamp}
                      className="text-muted text-[11px] font-medium tracking-[0.12em] uppercase"
                    >
                      {formatter.format(new Date(explicitTimestamp))}
                    </time>
                  ) : (
                    <span
                      className="text-muted text-[11px] font-medium tracking-[0.12em] uppercase"
                      data-authorship-time-status="unknown"
                    >
                      {t("common.unknown")}
                    </span>
                  )}
                </div>
                <p className="mt-3 text-sm leading-relaxed">
                  {excerptText(entry.text)}
                </p>
              </li>
            );
          })}
        </ol>
      </div>
    </aside>
  );
}
