import { useState, type PropsWithChildren } from "react";
import { Link, matchPath, useLocation } from "react-router-dom";

import {
  resolveScenarioInventory,
  scenarioInventoryMessageKey,
} from "@/api/hooks/scenarioInventory";
import { useRunScenarios } from "@/api/hooks/useScenarioCapabilities";
import { useRunDetails } from "@/api/hooks/useRunDetails";
import { coreRunIdFromDetails } from "@/api/runIdentity";
import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { AppMobileNav } from "@/app/layout/AppMobileNav";
import { ConnectedTemporalScrubber } from "@/app/layout/ConnectedTemporalScrubber";
import { withoutReplayOverrides } from "@/app/providers/temporal-url";
import { resolveRoutePrefetchEntry } from "@/app/routes/routeManifest";
import { GlobalRuntimeBanner } from "@/app/layout/GlobalRuntimeBanner";
import type { CounterfactualMode } from "@/app/providers/scenario-scope";
import { useFeatureFlags } from "@/app/providers/FeatureFlagProvider";
import { useMaybeCounterfactual } from "@/app/providers/useCounterfactual";
import { CommandPalette } from "@/features/commandPalette";
import { GlobalShortcuts } from "@/app/layout/GlobalShortcuts";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { useIsMobile } from "@/shared/ui/responsive";
import { CounterfactualModeSwitch } from "@/shared/ui/counterfactual/CounterfactualModeSwitch";
import { ScenarioPicker } from "@/shared/ui/counterfactual/ScenarioPicker";
import { TrustInspector } from "@/shared/ui/trust-view";
import Header from "@/app/layout/Header";
import Sidebar from "@/app/layout/Sidebar";

function resolveRunId(pathname: string) {
  const detailMatch =
    matchPath({ path: "/runs/:runId/*", end: false }, pathname) ??
    matchPath({ path: "/runs/:runId", end: true }, pathname);
  const runId = detailMatch?.params.runId ?? null;
  return runId && runId !== "compare" && runId !== "cycle-board" ? runId : null;
}

function CounterfactualShellRail({ runId }: { runId: string }) {
  const { t } = useI18n();
  const counterfactual = useMaybeCounterfactual();
  const runDetailsQuery = useRunDetails(runId, { resolveCurrentAlias: true });
  const observedCoreRunId = coreRunIdFromDetails(runDetailsQuery.data?.run);
  const runDetailsSettled =
    !runDetailsQuery.isFetching &&
    (runDetailsQuery.isFetchedAfterMount ||
      (runDetailsQuery.isSuccess && observedCoreRunId === runId));
  const currentRunId =
    runDetailsSettled && runDetailsQuery.isSuccess && !runDetailsQuery.isError
      ? observedCoreRunId
      : undefined;
  const scenariosQuery = useRunScenarios(currentRunId, {
    enabled: currentRunId !== undefined,
  });
  const { inventoryState, scenarios } = currentRunId
    ? resolveScenarioInventory(currentRunId, scenariosQuery)
    : {
        inventoryState:
          runDetailsSettled && runDetailsQuery.isError
            ? ({ kind: "error" } as const)
            : runDetailsSettled && runDetailsQuery.isSuccess
              ? ({ kind: "empty" } as const)
              : ({ kind: "pending" } as const),
        scenarios: [],
      };
  const firstScenarioId = scenarios[0]?.id ?? null;
  const disabledReason =
    inventoryState.kind === "available"
      ? null
      : t(scenarioInventoryMessageKey(inventoryState));

  const handleModeChange = (mode: CounterfactualMode) => {
    if (!counterfactual) {
      return;
    }
    if (mode !== "actual" && !counterfactual.scenarioId && firstScenarioId) {
      counterfactual.setScenarioId(firstScenarioId);
    }
    counterfactual.setMode(mode);
  };

  return (
    <div
      className="border-border bg-background/80 mb-4 flex flex-wrap items-center justify-between gap-3 rounded-md border px-3 py-2"
      data-print-hidden="true"
      data-testid="counterfactual-shell-rail"
    >
      <CounterfactualModeSwitch
        disabled={inventoryState.kind !== "available"}
        value={counterfactual?.mode ?? "actual"}
        onChange={handleModeChange}
      />
      <ScenarioPicker
        className="min-w-[16rem] flex-1 sm:flex-none"
        disabledReason={disabledReason}
        scenarios={scenarios}
      />
    </div>
  );
}

export default function AppShell({ children }: PropsWithChildren) {
  const [commandPaletteOpen, setCommandPaletteOpen] = useState(false);
  const [shortcutsHelpOpen, setShortcutsHelpOpen] = useState(false);
  const { t } = useI18n();
  const { flags } = useFeatureFlags();
  const isMobile = useIsMobile();
  const location = useLocation();
  const authz = useMaybeAuthz();
  const canViewRuns = authz?.status === "ready" && authz.can("runs.view");
  const runId = resolveRunId(location.pathname);
  const kind = resolveRoutePrefetchEntry(location.pathname)?.entry.kind;
  // A single cursor cannot bind a strict replay packet or the deck's mixed reads.
  const replayOnly =
    kind === "runPaper" || kind === "caseInspection" || kind === "runDeck";
  const replaySearch = replayOnly
    ? withoutReplayOverrides(location.search)
    : location.search;
  const unsupportedSelection = replaySearch !== location.search;

  return (
    <div className="atlas-shell-frame" data-testid="app-shell">
      {flags.enableCommandPalette ? (
        <CommandPalette
          open={commandPaletteOpen}
          onOpenChange={setCommandPaletteOpen}
        />
      ) : null}
      <GlobalShortcuts
        open={shortcutsHelpOpen}
        onOpenChange={setShortcutsHelpOpen}
      />
      <TrustInspector />
      <a
        href="#main-content"
        className="border-line bg-panel text-text sr-only top-4 left-4 z-50 rounded-full border px-4 py-2 text-sm font-semibold focus:not-sr-only focus:absolute"
        data-print-hidden="true"
      >
        {t("common.skipToContent")}
      </a>
      <div className="atlas-shell">
        <div className="app-shell">
          <Sidebar />
          <div className="surface">
            <GlobalRuntimeBanner />
            <Header
              onOpenHelp={() => setShortcutsHelpOpen(true)}
              onOpenSearch={() => setCommandPaletteOpen(true)}
            />
            {!replayOnly && (
              <ConnectedTemporalScrubber
                className={runId ? "mb-2" : "mb-4"}
                runId={runId}
              />
            )}
            {!replayOnly &&
            runId &&
            flags.enableWhatIfAnalysis &&
            canViewRuns ? (
              <CounterfactualShellRail runId={runId} />
            ) : null}
            <main id="main-content" className="shell-main" tabIndex={-1}>
              {unsupportedSelection ? (
                <div role="alert">
                  <p>{t("common.replayTimeUnsupported")}</p>
                  <Link
                    reloadDocument
                    to={{
                      pathname: location.pathname,
                      search: replaySearch,
                      hash: location.hash,
                    }}
                    className="underline"
                  >
                    {t("common.openWithoutTime")}
                  </Link>
                </div>
              ) : (
                children
              )}
            </main>
          </div>
        </div>
      </div>
      {isMobile && <AppMobileNav />}
    </div>
  );
}
