import { useCallback, useEffect, useMemo, useState } from "react";
import { matchPath, useLocation, useNavigate } from "react-router-dom";
import {
  Activity,
  AlignJustify,
  Archive,
  Bot,
  Bug,
  Database,
  FileText,
  FlaskConical,
  GitBranch,
  LayoutDashboard,
  ListChecks,
  Network,
  PanelTop,
  Scale,
  ShieldCheck,
  Sun,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";

import {
  createCapabilitySearchRequest,
  useCapabilitySearch,
} from "@/api/hooks/useCapabilitySearch";
import { useAuthzDecision, useMaybeAuthz } from "@/app/authz/AuthzProvider";
import {
  CommandDialog,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandSeparator,
  CommandShortcut,
} from "@polisyos/atlas-ui";
import { useDensity } from "@/app/providers/DensityProvider";
import {
  composerRouteHandle,
  listComposerDrafts,
  type ComposerDraftListResult,
} from "@/features/composer";
import { useFeatureFlags } from "@/app/providers/FeatureFlagProvider";
import { useTheme } from "@/app/providers/ThemeProvider";
import {
  getCommandPaletteSurfaceEntries,
  isSurfaceSelectionAvailable,
  type CommandPaletteSurfaceEntry,
  type SurfaceSelectionAccessContext,
  type SurfaceId,
} from "@/app/surfaces/surfaceRegistry";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { epochNonreceipt } from "@/shared/lib/domain/epochSemantics";
import { useGlobalShortcut } from "@/shared/lib/hooks";
import { WORKSPACES, type WorkspaceKey } from "@/app/workspaces";

const SURFACE_ICONS: Partial<Record<SurfaceId, LucideIcon>> = {
  "fabric.connectorCards": Database,
  "fabric.freshnessBraid": Activity,
  "runs.agents": Bot,
  "runs.ambientTelemetry": Activity,
  "runs.artifacts": Archive,
  "runs.causal": Network,
  "runs.causalAtlas": Network,
  "runs.debug": Bug,
  "runs.disputeRegistry": Scale,
  "runs.evidence": FileText,
  "runs.governance": ShieldCheck,
  "runs.overview": PanelTop,
  "runs.runChoreography": GitBranch,
  "runs.workflow": GitBranch,
  "workspace.commandCenter": LayoutDashboard,
  "workspace.evidenceFabric": Database,
  "workspace.lexKnowledge": Network,
  "workspace.platformHealth": Activity,
  "workspace.runsDecisions": ListChecks,
  "workspace.scenarioComposer": FlaskConical,
};
const capabilityEpoch = epochNonreceipt();

function SurfaceCommandItem({
  label,
  onSelect,
  surface,
}: {
  label: string;
  onSelect: () => void;
  surface: CommandPaletteSurfaceEntry;
}) {
  const Icon = SURFACE_ICONS[surface.id] ?? PanelTop;
  const searchValue = [
    label,
    surface.id,
    surface.routeId,
    surface.labelKey,
    surface.descriptionKey,
    ...surface.aliases,
    ...(surface.legacyAliases ?? []),
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <CommandItem value={searchValue} onSelect={onSelect}>
      <Icon />
      <span>{label}</span>
      {surface.command.shortcut ? (
        <CommandShortcut>{surface.command.shortcut}</CommandShortcut>
      ) : null}
    </CommandItem>
  );
}

type CommandPaletteProps = Readonly<{
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
}>;

export function CommandPalette({ open, onOpenChange }: CommandPaletteProps) {
  const [localOpen, setLocalOpen] = useState(false);
  const isOpen = open ?? localOpen;
  const setOpen = useCallback(
    (next: boolean | ((current: boolean) => boolean)) => {
      const resolved = typeof next === "function" ? next(isOpen) : next;
      if (open === undefined) {
        setLocalOpen(resolved);
      }
      onOpenChange?.(resolved);
    },
    [isOpen, onOpenChange, open],
  );
  const [capabilityQuery, setCapabilityQuery] = useState("");
  const location = useLocation();
  const navigate = useNavigate();
  const authzDecision = useAuthzDecision();
  const authz = useMaybeAuthz();
  const { flags } = useFeatureFlags();
  const { t } = useI18n();
  const { resolvedTheme, toggleTheme } = useTheme();
  const { cycleDensity, density } = useDensity();
  const commandPaletteEnabled = flags.enableCommandPalette;
  const capabilitySearchActive =
    commandPaletteEnabled && isOpen && capabilityQuery.trim().length > 0;
  const capabilitySearchRequest = useMemo(
    () =>
      createCapabilitySearchRequest(
        capabilityQuery,
        "command-palette-capability-discovery",
      ),
    [capabilityQuery],
  );
  const capabilitySearch = useCapabilitySearch(
    capabilitySearchRequest,
    undefined,
    capabilitySearchActive,
  );
  const capturedResponse = capabilitySearch.data?.response;
  const capturedRequest = capturedResponse?.request.search;
  const capabilityResponse =
    capabilitySearchActive &&
    !capabilitySearch.isError &&
    !capabilitySearch.isLoading &&
    capturedRequest?.query_text === capabilitySearchRequest.search.query_text &&
    capturedRequest.request_id === capabilitySearchRequest.search.request_id
      ? capturedResponse
      : undefined;
  const capabilityCandidates = capabilityResponse?.results ?? [];
  const observedAtLabel = t("epochChrome.observedAt");

  const draftTenantId =
    authz?.status === "ready" &&
    authz.decision.kind === "verified" &&
    authz.decision.isWorkspaceAllowed("scenarioComposer") &&
    authz.user?.principal_type === "user"
      ? authz.user.tenant_id
      : null;
  const draftUserId = draftTenantId ? (authz?.user?.user_id ?? null) : null;
  const draftSessionGeneration =
    draftTenantId && draftUserId ? authz?.sessionGeneration : null;
  const draftScopeKey =
    draftTenantId &&
    draftUserId &&
    draftSessionGeneration !== null &&
    draftSessionGeneration !== undefined
      ? JSON.stringify([draftTenantId, draftUserId, draftSessionGeneration])
      : null;
  const canDiscoverDrafts = draftScopeKey !== null;
  const [draftListState, setDraftListState] = useState<{
    identity: string;
    result: ComposerDraftListResult | null;
  } | null>(null);

  useEffect(() => {
    if (
      !isOpen ||
      !canDiscoverDrafts ||
      !draftScopeKey ||
      !draftTenantId ||
      !draftUserId
    ) {
      setDraftListState(null);
      return;
    }

    let current = true;
    setDraftListState({ identity: draftScopeKey, result: null });
    void listComposerDrafts({ tenantId: draftTenantId, userId: draftUserId })
      .then((result) => {
        if (current) {
          setDraftListState({ identity: draftScopeKey, result });
        }
      })
      .catch(() => {
        if (current) {
          setDraftListState({
            identity: draftScopeKey,
            result: { status: "unavailable" },
          });
        }
      });
    return () => {
      current = false;
    };
  }, [canDiscoverDrafts, draftScopeKey, draftTenantId, draftUserId, isOpen]);
  const currentDraftResult =
    canDiscoverDrafts && draftListState?.identity === draftScopeKey
      ? draftListState.result
      : null;
  const savedDrafts =
    currentDraftResult?.status === "available" ? currentDraftResult.drafts : [];

  useGlobalShortcut(
    "command-palette",
    { key: "k", meta: true },
    "Open command palette",
    () => setOpen((o) => !o),
    { enabled: commandPaletteEnabled, group: "Global" },
  );

  useEffect(() => {
    if (!isOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        setOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [isOpen]);

  const runCommand = useCallback((command: () => void) => {
    setOpen(false);
    command();
  }, []);

  const matchedRunId =
    matchPath("/runs/:runId/*", location.pathname)?.params.runId ??
    matchPath("/runs/:runId", location.pathname)?.params.runId ??
    null;
  const currentRunId =
    matchedRunId === "compare" || matchedRunId === "cycle-board"
      ? null
      : matchedRunId;
  const surfaceEntries = useMemo(() => {
    const access: SurfaceSelectionAccessContext = {
      canAccessPermission: (permission) =>
        authzDecision.kind === "verified" && authzDecision.can(permission),
      isWorkspaceAllowed: (workspaceKey) =>
        authzDecision.kind === "verified" &&
        authzDecision.isWorkspaceAllowed(workspaceKey),
      isFeatureEnabled: (featureFlag) => flags[featureFlag],
      isWorkspaceEnabled: (workspaceKey: WorkspaceKey) => {
        const workspace = WORKSPACES[workspaceKey];
        return workspace.featureFlag ? flags[workspace.featureFlag] : true;
      },
    };
    return getCommandPaletteSurfaceEntries({
      ...access,
      runId: currentRunId,
    }).filter(
      (surface) =>
        surface.command.group !== "runSurfaces" ||
        isSurfaceSelectionAvailable(surface, access),
    );
  }, [authzDecision, currentRunId, flags]);
  const navigationItems = surfaceEntries.filter(
    (surface) => surface.command.group === "navigation",
  );
  const runSurfaceItems = surfaceEntries.filter(
    (surface) => surface.command.group === "runSurfaces",
  );
  const workspaceSurfaceItems = surfaceEntries.filter(
    (surface) => surface.command.group === "workspaceSurfaces",
  );

  if (!commandPaletteEnabled) {
    return null;
  }

  return (
    <CommandDialog
      open={isOpen}
      onOpenChange={setOpen}
      title={t("shared.ui.command.paletteTitle")}
      closeLabel={t("common.close")}
    >
      <CommandInput
        placeholder={t("commandPalette.placeholder")}
        value={capabilityQuery}
        onValueChange={setCapabilityQuery}
      />
      <CommandList>
        {!capabilitySearchActive ? (
          <CommandEmpty>{t("commandPalette.noResults")}</CommandEmpty>
        ) : null}

        <CommandGroup heading={t("commandPalette.navigation")}>
          {navigationItems.map((surface) => (
            <SurfaceCommandItem
              key={surface.id}
              surface={surface}
              label={t(surface.labelKey)}
              onSelect={() =>
                runCommand(() => {
                  void navigate(surface.href);
                })
              }
            />
          ))}
        </CommandGroup>

        {runSurfaceItems.length > 0 ? (
          <>
            <CommandSeparator />
            <CommandGroup heading={t("commandPalette.runSurfaces")}>
              {runSurfaceItems.map((surface) => (
                <SurfaceCommandItem
                  key={surface.id}
                  surface={surface}
                  label={t(surface.labelKey)}
                  onSelect={() =>
                    runCommand(() => {
                      void navigate(surface.href);
                    })
                  }
                />
              ))}
            </CommandGroup>
          </>
        ) : null}

        {workspaceSurfaceItems.length > 0 ? (
          <>
            <CommandSeparator />
            <CommandGroup heading={t("commandPalette.workspaceSurfaces")}>
              {workspaceSurfaceItems.map((surface) => (
                <SurfaceCommandItem
                  key={surface.id}
                  surface={surface}
                  label={t(surface.labelKey)}
                  onSelect={() =>
                    runCommand(() => {
                      void navigate(surface.href);
                    })
                  }
                />
              ))}
            </CommandGroup>
          </>
        ) : null}

        {isOpen && canDiscoverDrafts ? (
          <>
            <CommandSeparator />
            <CommandGroup heading={t("commandPalette.savedDrafts")}>
              {currentDraftResult === null ? (
                <CommandItem disabled>
                  <span role="status">{t("common.loading")}</span>
                </CommandItem>
              ) : currentDraftResult.status === "unavailable" ? (
                <CommandItem disabled>
                  <span role="status">
                    {t("commandPalette.draftsUnavailable")}
                  </span>
                </CommandItem>
              ) : savedDrafts.length === 0 ? (
                <CommandItem disabled>
                  <span>{t("commandPalette.noSavedDrafts")}</span>
                </CommandItem>
              ) : (
                savedDrafts.map((draft) => {
                  const modeLabel = t(
                    draft.mode === "nl"
                      ? "pages.composer.naturalLanguage"
                      : "pages.composer.workflow",
                  );
                  const brief =
                    draft.mode === "nl" && "nlRequest" in draft.values
                      ? draft.values.nlRequest.trim()
                      : draft.values.executionIntent.trim();
                  const label = [
                    modeLabel,
                    brief || t("pages.composer.title"),
                    draft.fromRunId,
                  ]
                    .filter(Boolean)
                    .join(" · ");
                  return (
                    <CommandItem
                      key={`${draft.key}:${draft.updatedAt}`}
                      value={`${label} ${draft.key}`}
                      onSelect={() =>
                        runCommand(() => {
                          void navigate(
                            composerRouteHandle.buildHref({
                              mode: draft.mode,
                              fromRun: draft.fromRunId,
                            }),
                          );
                        })
                      }
                    >
                      <FlaskConical />
                      <span>{label}</span>
                    </CommandItem>
                  );
                })
              )}
            </CommandGroup>
          </>
        ) : null}

        {capabilitySearchActive ? (
          <>
            <CommandSeparator />
            {/* The capability owner matches indexed fields beyond the display text. */}
            <CommandGroup forceMount heading={t("capabilityDiscovery.title")}>
              {capabilityCandidates.map((candidate) => (
                <CommandItem
                  className="items-start"
                  key={candidate.capability_ref}
                  value={[
                    candidate.label,
                    candidate.description,
                    candidate.capability_ref,
                    candidate.resource_kind,
                  ].join(" ")}
                  onSelect={() =>
                    runCommand(() => {
                      void navigate(
                        `/evidence?capability=${encodeURIComponent(candidate.capability_ref)}`,
                      );
                    })
                  }
                >
                  <Database />
                  <span className="min-w-0">
                    <span className="block font-medium">
                      {candidate.label} ·{" "}
                      {t("capabilityDiscovery.candidateLabel")} ·{" "}
                      {candidate.resource_kind}
                    </span>
                    <span className="text-muted-foreground block text-xs">
                      <span>
                        {observedAtLabel}: {candidate.time.observed_at}
                      </span>{" "}
                      ·{" "}
                      <span
                        data-epoch-presentation={capabilityEpoch.kind}
                        data-epoch-status={capabilityEpoch.status}
                      >
                        {t("epochChrome.notEstablished")}
                      </span>
                    </span>
                    {(
                      [
                        ["discovery", candidate.discovery_result],
                        ["execution", candidate.execution_result],
                        ["authority", candidate.authority_result],
                      ] as const
                    ).map(([role, proof]) => (
                      <span
                        key={role}
                        className="text-muted-foreground block text-xs"
                      >
                        {role} · {proof.state} · {observedAtLabel}:{" "}
                        {proof.time.observed_at}
                      </span>
                    ))}
                  </span>
                </CommandItem>
              ))}
              {capabilityCandidates.length === 0 ? (
                <CommandItem disabled>
                  <Database />
                  {capabilityResponse ? (
                    <span className="min-w-0">
                      <span className="block">
                        {t("commandPalette.candidateFrontier")} ·{" "}
                        {capabilityResponse.frontier.completeness_status}
                        {capabilityResponse.frontier.incompleteness_reasons
                          .length > 0
                          ? ` · ${capabilityResponse.frontier.incompleteness_reasons.join(", ")}`
                          : ""}
                      </span>
                      <span className="text-muted-foreground block text-xs">
                        {observedAtLabel}: {capabilityResponse.time.observed_at}
                      </span>
                    </span>
                  ) : (
                    <span role="status">
                      {capabilitySearch.isError
                        ? t("capabilityDiscovery.unavailable")
                        : capabilitySearch.isLoading
                          ? t("common.loading")
                          : t("common.unknown")}
                    </span>
                  )}
                </CommandItem>
              ) : null}
            </CommandGroup>
          </>
        ) : null}

        <CommandSeparator />

        <CommandGroup heading={t("commandPalette.appearance")}>
          <CommandItem
            onSelect={() =>
              runCommand(() => {
                toggleTheme();
              })
            }
          >
            <Sun />
            <span>{t("commandPalette.toggleTheme")}</span>
            <CommandShortcut>
              {t("pages.platform.appearance.themeShortcut")}
            </CommandShortcut>
          </CommandItem>
          <CommandItem
            onSelect={() =>
              runCommand(() => {
                cycleDensity();
              })
            }
          >
            <AlignJustify />
            <span>{t("commandPalette.cycleDensity")}</span>
            <CommandShortcut>
              {t("pages.platform.appearance.densityShortcut")}
            </CommandShortcut>
          </CommandItem>
          <CommandSeparator />
          <CommandItem disabled>
            <Sun />
            <span>
              {t(`pages.platform.appearance.themeOptions.${resolvedTheme}`)}
            </span>
            <CommandShortcut>
              {t(`pages.platform.appearance.densityOptions.${density}`)}
            </CommandShortcut>
          </CommandItem>
        </CommandGroup>
      </CommandList>
    </CommandDialog>
  );
}
