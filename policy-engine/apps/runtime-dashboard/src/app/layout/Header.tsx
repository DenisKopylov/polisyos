import { useLocation } from "react-router-dom";
import { CircleHelp, Search } from "lucide-react";

import { useAuthzDecision, useMaybeAuthz } from "@/app/authz/AuthzProvider";
import {
  createCapabilitySearchRequest,
  useCapabilitySearch,
} from "@/api/hooks/useCapabilitySearch";
import { useHealth } from "@/api/hooks/useHealth";
import { useFeatureFlags } from "@/app/providers/FeatureFlagProvider";
import { useInterfaceMode } from "@/app/providers/InterfaceModeProvider";
import { useTheme } from "@/app/providers/ThemeProvider";
import { PrefetchButton } from "@/app/routes/PrefetchButton";
import {
  getWorkspaceNavigationWithOptions,
  resolveWorkspaceKey,
  WORKSPACES,
} from "@/app/workspaces";
import { useRunsLiveStatus } from "@/app/providers/RunsLiveProvider";
import { useRunsSample } from "@/features/runs";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { SUPPORTED_LOCALES } from "@/shared/i18n/locale";
import { formatTime } from "@/shared/lib/utils";
import { JanusGlyph } from "@/shared/brand/JanusGlyph";
import { Badge, Button } from "@polisyos/atlas-ui";
import MyAccess from "./MyAccess";
import { TrustViewToggle } from "@/shared/ui/trust-view";
import {
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import {
  authorityStatusBadgeProps,
  issueReviewRequiredPresentation,
} from "@/shared/ui/AuthorityStatusPresentation";

function resolveHealthBadge(status: string | undefined, unavailable: string) {
  if (status) {
    return <Badge kind="neutral">{status}</Badge>;
  }
  return <Badge kind="neutral">{unavailable}</Badge>;
}

type HeaderProps = Readonly<{
  onOpenHelp?: () => void;
  onOpenSearch?: () => void;
}>;

export default function Header({ onOpenHelp, onOpenSearch }: HeaderProps) {
  const location = useLocation();
  const healthQuery = useHealth();
  const { isClerk, mode } = useInterfaceMode();
  const capabilitySearchQuery = useCapabilitySearch(
    createCapabilitySearchRequest("", "header-capability-discovery"),
    undefined,
    !isClerk,
  );
  const runsQuery = useRunsSample();
  const runsLive = useRunsLiveStatus();
  const authzDecision = useAuthzDecision();
  const authz = useMaybeAuthz();
  const { flags } = useFeatureFlags();
  const atlasEnabled = flags.enableAtlasV2;
  const { resolvedTheme, theme, toggleTheme } = useTheme();
  const { locale, setLocale, t } = useI18n();
  const workspace = WORKSPACES[resolveWorkspaceKey(location.pathname)];
  const header = workspace.resolveHeader(location.pathname);
  const capabilityCount = capabilitySearchQuery.isError
    ? undefined
    : capabilitySearchQuery.data?.response.results.length;
  const runs = runsQuery.data?.runs ?? [];
  const runsPage = runsQuery.data?.page;
  const reviewFacts: unknown[] = runs.map(
    (run) => run.decision_review_required,
  );
  const reviewRuns = reviewFacts.filter((fact) => fact === true).length;
  const hasPositiveReviewFact = reviewRuns > 0;
  const sampleComplete =
    runsPage != null &&
    runsPage.next_cursor == null &&
    runsPage.count === runs.length &&
    runsPage.total === runsPage.count;
  const reviewPresentation = hasPositiveReviewFact
    ? issueReviewRequiredPresentation([true])
    : sampleComplete
      ? issueReviewRequiredPresentation(reviewFacts)
      : issueReviewRequiredPresentation(undefined);
  const navigation = getWorkspaceNavigationWithOptions(flags, {
    isAllowed: (ws) =>
      authzDecision.kind === "verified" &&
      authzDecision.isWorkspaceAllowed(ws.key),
    mode,
  });
  const runsWorkspace = navigation.find((item) => item.key === "runsDecisions");
  const composerWorkspace = navigation.find(
    (item) => item.key === "scenarioComposer",
  );
  const liveUpdatedAt = runsLive.lastEventAt
    ? formatTime(runsLive.lastEventAt, locale)
    : null;
  const verifiedRoles =
    authz?.status === "ready" &&
    authz.decision.kind === "verified" &&
    authz.user?.principal_type === "user"
      ? [...authz.roles].sort()
      : null;

  return (
    <header className="topbar" data-testid="shell-header">
      <div className="topbar-copy">
        {atlasEnabled ? (
          <div className="topbar-brand-chip">
            <JanusGlyph
              decorative
              data-testid="atlas-logo-mark-24"
              inverted={resolvedTheme === "dark"}
              size={24}
              variant="mark"
            />
            <span>
              {isClerk
                ? t("shell.header.shellLite")
                : t("shell.header.analystShell")}
            </span>
          </div>
        ) : null}
        <p className="eyebrow">{t(header.eyebrowKey)}</p>
        <h2>{t(header.titleKey)}</h2>
        <p className="topbar-subtitle">{t(header.subtitleKey)}</p>
      </div>

      <div className="topbar-actions">
        {onOpenSearch && flags.enableCommandPalette ? (
          <Button
            type="button"
            size="sm"
            variant="ghost"
            onClick={onOpenSearch}
          >
            <Search aria-hidden="true" />
            <span>{t("shell.header.searchWork")}</span>
          </Button>
        ) : null}
        {onOpenHelp ? (
          <Button type="button" size="sm" variant="ghost" onClick={onOpenHelp}>
            <CircleHelp aria-hidden="true" />
            <span>{t("shell.header.help")}</span>
          </Button>
        ) : null}
        <MyAccess />
        {!isClerk && (
          <>
            {healthQuery.isLoading ? (
              <Badge kind="neutral">{t("shell.header.checking")}</Badge>
            ) : null}
            {healthQuery.isError ? (
              <Badge kind="fail">{t("shell.header.unavailable")}</Badge>
            ) : null}
            {!healthQuery.isLoading && !healthQuery.isError
              ? resolveHealthBadge(
                  healthQuery.data?.status,
                  t("shell.header.unavailable"),
                )
              : null}
            <Badge kind={runsLive.status === "live" ? "info" : "neutral"}>
              {runsLive.status === "live"
                ? t("shell.header.live")
                : t("shell.header.liveFallback")}
            </Badge>
            <Badge kind="neutral">
              {liveUpdatedAt
                ? t("shell.header.updatedAt", { time: liveUpdatedAt })
                : t("shell.header.checking")}
            </Badge>
            <Badge kind="neutral">
              {t("shell.header.capabilities")}:{" "}
              {capabilityCount ?? t("common.unknown")}
            </Badge>
            <div
              className="grid gap-1"
              data-testid="header-review-required-readout"
            >
              <Badge {...authorityStatusBadgeProps(reviewPresentation)}>
                {reviewRuns > 0
                  ? sampleComplete
                    ? t("shell.header.runsInReview", { count: reviewRuns })
                    : t("shell.header.runsInReviewSample", {
                        count: reviewRuns,
                      })
                  : sampleComplete &&
                      reviewPresentation.recognition === "recognized"
                    ? t("shell.header.noRunsRequireReviewInSample")
                    : t("shell.header.reviewSampleUnknown")}
              </Badge>
              <details
                className="text-xs"
                data-testid="header-review-epoch-limitation"
              >
                <summary className="text-muted cursor-pointer">
                  {t("epochChrome.notEstablished")}
                </summary>
                <TimeSemanticsLabel
                  className="mt-2"
                  epochSemantics={epochNonreceipt()}
                />
              </details>
            </div>
          </>
        )}
        <Badge
          kind="neutral"
          data-testid="header-verified-roles"
          data-role-state={
            verifiedRoles === null
              ? "unverified"
              : verifiedRoles.length === 0
                ? "not_reported"
                : "verified"
          }
        >
          {verifiedRoles === null
            ? t("shell.header.roleUnverified")
            : verifiedRoles.length === 0
              ? t("shell.header.roleNotReported")
              : `${t("shell.header.verifiedRoles")}: ${verifiedRoles.join(", ")}`}
        </Badge>
        <Button
          type="button"
          size="sm"
          variant="ghost"
          aria-label={t("shell.header.theme")}
          onClick={toggleTheme}
        >
          {t(`shell.header.themeMode.${theme}`)}
        </Button>
        <TrustViewToggle />
        {SUPPORTED_LOCALES.map((value) => (
          <Button
            key={value}
            type="button"
            size="sm"
            variant={locale === value ? "primary" : "ghost"}
            data-testid={`locale-switch-${value}`}
            aria-label={`${t("shell.header.locale")} ${t(`common.locale.${value}`)}`}
            onClick={() => setLocale(value)}
          >
            {t(`common.locale.${value}`)}
          </Button>
        ))}
        {!isClerk && runsWorkspace ? (
          <PrefetchButton
            to={runsWorkspace.path}
            prefetch="intent"
            variant="ghost"
          >
            {t("shell.header.openRuns")}
          </PrefetchButton>
        ) : null}
        {!isClerk && composerWorkspace ? (
          <PrefetchButton
            to={composerWorkspace.path}
            prefetch="intent"
            variant="primary"
          >
            {t("shell.header.launchScenario")}
          </PrefetchButton>
        ) : null}
      </div>
    </header>
  );
}
