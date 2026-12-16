import en from "@/shared/i18n/locales/en.json";
import ru from "@/shared/i18n/locales/ru.json";
import uk from "@/shared/i18n/locales/uk.json";

import {
  getChildSurfaces,
  getCommandPaletteSurfaceEntries,
  getNestedSurfacesForWorkspace,
  getRunPanelSurfaceBySelectionSlug,
  getSurfaceById,
  isSurfaceSelectionAvailable,
  PANEL_SURFACES,
  RUN_DETAIL_SURFACES,
  SURFACE_REGISTRY,
} from "./surfaceRegistry";

describe("surface registry", () => {
  it("keeps run tabs in the registry and outside top-level sidebar placement", () => {
    expect(RUN_DETAIL_SURFACES.map((surface) => surface.id)).toEqual([
      "runs.overview",
      "runs.causal",
      "runs.governance",
      "runs.evidence",
      "runs.workflow",
      "runs.artifacts",
      "runs.agents",
      "runs.debug",
    ]);
    expect(
      RUN_DETAIL_SURFACES.every(
        (surface) => surface.placement === "workspace-tab",
      ),
    ).toBe(true);
  });

  it("keeps fixed surfaces independent of capability discovery", () => {
    expect(
      SURFACE_REGISTRY.every((surface) => !("requiredCapabilities" in surface)),
    ).toBe(true);
  });

  it("resolves nested panels under parent surfaces", () => {
    expect(getSurfaceById("runs.causalAtlas")?.parentId).toBe("runs.causal");
    expect(
      getChildSurfaces("runs.causal").map((surface) => surface.id),
    ).toEqual(["runs.causalAtlas", "runs.identifiabilitySurface"]);
    expect(
      getChildSurfaces("runs.overview").map((surface) => surface.id),
    ).toEqual([
      "runs.sensitivityRotor",
      "runs.cohortTimeTraveler",
      "runs.stakeholderLens",
      "runs.argumentMap",
      "runs.comprehensionLayer",
      "runs.glossaryLens",
      "runs.confidenceLadder",
      "runs.thresholdContract",
      "runs.globalTrustDial",
      "runs.annotationSurface",
      "runs.readingOnboarding",
    ]);
    expect(
      getChildSurfaces("runs.artifacts").map((surface) => surface.id),
    ).toEqual([
      "runs.modelCard",
      "runs.publicViewer",
      "runs.evidenceWallet",
      "runs.bureaucraticForms",
    ]);
    expect(
      getChildSurfaces("runs.evidence").map((surface) => surface.id),
    ).toEqual(["runs.embargoOverlay", "runs.coverageMap"]);
    expect(
      getChildSurfaces("runs.governance").map((surface) => surface.id),
    ).toEqual([
      "runs.stressTestTheatre",
      "runs.disputeRegistry",
      "runs.fairnessAudit",
      "runs.harmSurface",
      "runs.slowReviewMode",
      "runs.revocationLedger",
    ]);
    expect(
      getNestedSurfacesForWorkspace("runsDecisions").some(
        (surface) => surface.id === "runs.runChoreography",
      ),
    ).toBe(true);
  });

  it("presents sensitivity and stress-test evidence availability labels", () => {
    const commands = getCommandPaletteSurfaceEntries({ runId: "run-42" });
    const cases = [
      {
        panel: "sensitivityRotor",
        messages: "sensitivityAvailability",
        en: [
          "Sensitivity evidence availability",
          "Check whether the run has a selected E-value estimate.",
        ],
        ru: [
          "Доступность E-значения",
          "Проверить, доступно ли для этого запуска E-значение.",
        ],
        uk: [
          "Наявність доказів для аналізу чутливості",
          "Перевірити, чи доступне E-значення для цього запуску.",
        ],
      },
      {
        panel: "stressTestTheatre",
        messages: "stressTestAvailability",
        en: [
          "Stress-test evidence availability",
          "Check whether the run has a selected stress ranking.",
        ],
        ru: [
          "Доступность стресс-тестирования",
          "Проверить, доступно ли ранжирование стресс-сценариев для этого запуска.",
        ],
        uk: [
          "Наявність доказів для стрес-тесту",
          "Перевірити, чи доступне ранжування стрес-сценаріїв для цього запуску.",
        ],
      },
    ] as const;

    for (const entry of cases) {
      const command = commands.find(
        (item) => item.id === `runs.${entry.panel}`,
      );
      expect(command).toMatchObject({
        labelKey: `surfaceRegistry.panels.${entry.messages}.label`,
        descriptionKey: `surfaceRegistry.panels.${entry.messages}.description`,
      });
      for (const locale of ["en", "ru", "uk"] as const) {
        const catalog = { en, ru, uk }[locale];
        const { label, description } =
          catalog.surfaceRegistry.panels[entry.messages];
        expect([label, description], `${locale} ${entry.panel}`).toEqual(
          entry[locale],
        );
      }
    }
  });

  it("uses descriptive names while preserving panel identity and links", () => {
    const commands = getCommandPaletteSurfaceEntries({ runId: "run-42" });
    const cases = [
      {
        aliases: ["choreography", "run score", "event score"],
        en: "Run execution timeline",
        href: "/runs/run-42/workflow?surface=choreography",
        id: "runs.runChoreography",
        key: "surfaceRegistry.panels.runChoreography.label",
        messages: "runChoreography",
        routeId: "surface.runs.runChoreography",
        uk: "Часова шкала виконання запуску",
      },
      {
        aliases: ["causal atlas", "dag", "identification"],
        en: "Causal graph editor",
        href: "/runs/run-42/causal?surface=causal-atlas",
        id: "runs.causalAtlas",
        key: "surfaceRegistry.panels.causalAtlas.label",
        messages: "causalAtlas",
        routeId: "surface.runs.causalAtlas",
        uk: "Редактор причинного графа",
      },
      {
        aliases: ["cohort", "time traveler", "valid time", "policy overlay"],
        en: "Population group changes over time",
        href: "/runs/run-42/overview?surface=cohort-time-traveler",
        id: "runs.cohortTimeTraveler",
        key: "surfaceRegistry.panels.cohortTimeTraveler.label",
        messages: "cohortTimeTraveler",
        routeId: "surface.runs.cohortTimeTraveler",
        uk: "Зміни в групах населення з часом",
      },
    ] as const;
    const activeCatalogs = { en, uk } as const;

    for (const entry of cases) {
      expect(getSurfaceById(entry.id)).toMatchObject({
        aliases: entry.aliases,
        id: entry.id,
        labelKey: entry.key,
        routeId: entry.routeId,
      });
      expect(commands.find((surface) => surface.id === entry.id)).toMatchObject(
        { href: entry.href },
      );
      for (const locale of ["en", "uk"] as const) {
        expect(
          activeCatalogs[locale].surfaceRegistry.panels[entry.messages].label,
        ).toBe(entry[locale]);
      }
    }
  });

  it("adds contextual run surfaces to the command palette only when a run is active", () => {
    const withoutRun = getCommandPaletteSurfaceEntries();
    expect(withoutRun.some((surface) => surface.id === "runs.causal")).toBe(
      false,
    );
    expect(
      withoutRun.some((surface) => surface.id === "runs.ambientTelemetry"),
    ).toBe(false);

    const withRun = getCommandPaletteSurfaceEntries({
      runId: "run-42",
    });
    expect(withRun.find((surface) => surface.id === "runs.causal")?.href).toBe(
      "/runs/run-42/causal",
    );
    expect(
      withRun.find((surface) => surface.id === "runs.runChoreography")?.href,
    ).toBe("/runs/run-42/workflow?surface=choreography");
    expect(
      withRun.find((surface) => surface.id === "runs.ambientTelemetry")?.href,
    ).toBe("/runs/run-42/overview?surface=ambient-telemetry");
    expect(
      withRun.find((surface) => surface.id === "fabric.freshnessBraid")?.href,
    ).toBe("/evidence?runId=run-42&surface=freshness-braid");
    expect(
      withRun.find((surface) => surface.id === "fabric.connectorCards")?.href,
    ).toBe("/evidence?runId=run-42&surface=connector-cards");
    expect(
      withRun.find((surface) => surface.id === "runs.identifiabilitySurface")
        ?.href,
    ).toBe("/runs/run-42/overview?surface=identifiability-surface");
    expect(
      withRun.find((surface) => surface.id === "runs.sensitivityRotor")?.href,
    ).toBe("/runs/run-42/overview?surface=sensitivity-rotor");
    expect(
      withRun.find((surface) => surface.id === "runs.cohortTimeTraveler")?.href,
    ).toBe("/runs/run-42/overview?surface=cohort-time-traveler");
    expect(
      withRun.find((surface) => surface.id === "runs.stressTestTheatre")?.href,
    ).toBe("/runs/run-42/overview?surface=stress-test-theatre");
    expect(
      withRun.find((surface) => surface.id === "runs.stakeholderLens")?.href,
    ).toBe("/runs/run-42/overview?surface=stakeholder-lens");
    expect(
      withRun.find((surface) => surface.id === "runs.fairnessAudit")?.href,
    ).toBe("/runs/run-42/governance?surface=fairness-audit");
    expect(
      withRun.find((surface) => surface.id === "runs.harmSurface")?.href,
    ).toBe("/runs/run-42/governance?surface=harm-surface");
    expect(
      withRun.find((surface) => surface.id === "runs.embargoOverlay")?.href,
    ).toBe("/runs/run-42/overview?surface=embargo-overlay");
    expect(
      withRun.find((surface) => surface.id === "runs.slowReviewMode")?.href,
    ).toBe("/runs/run-42/governance?surface=slow-review");
    expect(
      withRun.find((surface) => surface.id === "runs.revocationLedger")?.href,
    ).toBe("/runs/run-42/governance?surface=revocation-ledger");
    expect(
      withRun.find((surface) => surface.id === "runs.argumentMap")?.href,
    ).toBe("/runs/run-42/overview?surface=argument-map");
    expect(
      withRun.find((surface) => surface.id === "runs.comprehensionLayer")?.href,
    ).toBe("/runs/run-42/overview?surface=comprehension-layer");
    expect(
      withRun.find((surface) => surface.id === "runs.glossaryLens")?.href,
    ).toBe("/runs/run-42/overview?surface=glossary-lens");
    expect(
      withRun.find((surface) => surface.id === "runs.confidenceLadder")?.href,
    ).toBe("/runs/run-42/overview?surface=confidence-ladder");
    expect(
      withRun.find((surface) => surface.id === "runs.modelCard")?.href,
    ).toBe("/runs/run-42/overview?surface=model-card");
    expect(
      withRun.find((surface) => surface.id === "runs.publicViewer")?.href,
    ).toBe("/runs/run-42/overview?surface=public-viewer");
    expect(
      withRun.find((surface) => surface.id === "runs.coverageMap")?.href,
    ).toBe("/runs/run-42/overview?surface=coverage-map");
    expect(
      withRun.find((surface) => surface.id === "runs.thresholdContract")?.href,
    ).toBe("/runs/run-42/overview?surface=threshold-contract");
    expect(
      withRun.find((surface) => surface.id === "runs.globalTrustDial")?.href,
    ).toBe("/runs/run-42/overview?surface=global-trust-dial");
    expect(
      withRun.find((surface) => surface.id === "runs.annotationSurface")?.href,
    ).toBe("/runs/run-42/overview?surface=annotation-surface");
    expect(
      withRun.find((surface) => surface.id === "runs.evidenceWallet")?.href,
    ).toBe("/runs/run-42/overview?surface=evidence-wallet");
    expect(
      withRun.find((surface) => surface.id === "runs.readingOnboarding")?.href,
    ).toBe("/runs/run-42/overview?surface=reading-onboarding");
    expect(
      withRun.find((surface) => surface.id === "runs.bureaucraticForms")?.href,
    ).toBe("/runs/run-42/overview?surface=bureaucratic-forms");
  });

  it("registers the Cycle Board as a review-only global workspace surface", () => {
    expect(getSurfaceById("runs.cycleBoard")).toMatchObject({
      command: { enabled: true, group: "workspaceSurfaces" },
      id: "runs.cycleBoard",
      kind: "workspace",
      parentId: "workspace.runsDecisions",
      permissionKey: "runs.review",
      placement: "panel",
      routeId: "runs.cycleBoard",
      workspaceKey: "runsDecisions",
    });
    expect(getSurfaceById("runs.cycleBoard")?.resolveHref({})).toBe(
      "/runs/cycle-board",
    );
    expect(
      getCommandPaletteSurfaceEntries({
        canAccessPermission: (permission) => permission !== "runs.review",
      }).some((surface) => surface.id === "runs.cycleBoard"),
    ).toBe(false);
    expect(
      getCommandPaletteSurfaceEntries({
        canAccessPermission: () => true,
      }).some((surface) => surface.id === "runs.cycleBoard"),
    ).toBe(true);
  });

  it("resolves unique run-panel selection slugs to their registered owners", () => {
    const runPanels = PANEL_SURFACES.filter(
      (surface) => surface.workspaceKey === "runsDecisions",
    );
    const slugs = runPanels.map((surface) => {
      const href = surface.resolveHref({ runId: "run-42" });
      expect(href).not.toBeNull();
      return new URL(href!, "https://policyos.invalid").searchParams.get(
        "surface",
      );
    });

    expect(slugs.every(Boolean)).toBe(true);
    expect(new Set(slugs).size).toBe(runPanels.length);
    runPanels.forEach((surface, index) => {
      expect(getRunPanelSurfaceBySelectionSlug(slugs[index])).toBe(surface);
    });
    expect(getRunPanelSurfaceBySelectionSlug("unknown-surface")).toBeNull();
    expect(getRunPanelSurfaceBySelectionSlug("freshness-braid")).toBeNull();
  });

  it("keeps unsupported run panels targetless and checks every ancestor gate", () => {
    const targetlessIds = [
      "runs.cohortTimeTraveler",
      "runs.stakeholderLens",
      "runs.fairnessAudit",
      "runs.harmSurface",
      "runs.embargoOverlay",
      "runs.slowReviewMode",
      "runs.revocationLedger",
      "runs.publicViewer",
    ] as const;
    for (const id of targetlessIds) {
      expect(getSurfaceById(id)?.selectionTargetTestId).toBeUndefined();
    }

    const coverageMap = getRunPanelSurfaceBySelectionSlug("coverage-map");
    const causalAtlas = getRunPanelSurfaceBySelectionSlug("causal-atlas");
    const stressTheatre = getRunPanelSurfaceBySelectionSlug(
      "stress-test-theatre",
    );
    expect(coverageMap).not.toBeNull();
    expect(causalAtlas).not.toBeNull();
    expect(stressTheatre).not.toBeNull();

    const access = {
      canAccessPermission: () => true,
      isFeatureEnabled: () => true,
      isWorkspaceAllowed: () => true,
      isWorkspaceEnabled: () => true,
    };
    expect(isSurfaceSelectionAvailable(coverageMap!, access)).toBe(true);
    expect(
      isSurfaceSelectionAvailable(coverageMap!, {
        ...access,
        canAccessPermission: (permission) => permission !== "evidence.review",
      }),
    ).toBe(false);
    expect(
      isSurfaceSelectionAvailable(causalAtlas!, {
        ...access,
        isFeatureEnabled: (flag) => flag !== "enableCausalGraph",
      }),
    ).toBe(false);
    expect(
      isSurfaceSelectionAvailable(stressTheatre!, {
        ...access,
        canAccessPermission: (permission) => permission !== "runs.review",
      }),
    ).toBe(false);
    expect(
      isSurfaceSelectionAvailable(coverageMap!, {
        ...access,
        isWorkspaceAllowed: () => false,
      }),
    ).toBe(false);
  });

  it("filters command surfaces through fixed availability and permission gates", () => {
    const surfaces = getCommandPaletteSurfaceEntries({
      canAccessPermission: (permission) => permission !== "runs.review",
      isWorkspaceAllowed: (workspaceKey) => workspaceKey !== "lexKnowledge",
      runId: "run-42",
    });

    expect(surfaces.some((surface) => surface.id === "runs.causal")).toBe(true);
    expect(surfaces.some((surface) => surface.id === "runs.governance")).toBe(
      false,
    );
    expect(
      surfaces.some((surface) => surface.id === "runs.disputeRegistry"),
    ).toBe(false);
    expect(
      surfaces.some((surface) => surface.id === "runs.stressTestTheatre"),
    ).toBe(true);
    expect(
      surfaces.some((surface) => surface.id === "runs.fairnessAudit"),
    ).toBe(false);
    expect(surfaces.some((surface) => surface.id === "runs.harmSurface")).toBe(
      false,
    );
    expect(
      surfaces.some((surface) => surface.id === "runs.slowReviewMode"),
    ).toBe(false);
    expect(
      surfaces.some((surface) => surface.id === "runs.revocationLedger"),
    ).toBe(false);
    expect(
      surfaces.some((surface) => surface.id === "runs.annotationSurface"),
    ).toBe(false);
    expect(
      surfaces.some((surface) => surface.id === "runs.evidenceWallet"),
    ).toBe(false);
    expect(
      surfaces.some((surface) => surface.id === "runs.readingOnboarding"),
    ).toBe(false);
    expect(surfaces.some((surface) => surface.id === "runs.coverageMap")).toBe(
      true,
    );
    expect(
      surfaces.some((surface) => surface.id === "workspace.lexKnowledge"),
    ).toBe(false);
  });

  it("keeps surface identifiers unique", () => {
    const ids = SURFACE_REGISTRY.map((surface) => surface.id);
    expect(new Set(ids).size).toBe(ids.length);
  });

  it("keeps parent links and semantic ids structurally valid", () => {
    const ids = new Set(SURFACE_REGISTRY.map((surface) => surface.id));
    const semanticIds = SURFACE_REGISTRY.map(
      (surface) => surface.semanticExplanationId,
    );
    const panelsWithoutParent: string[] = [];
    const surfacesWithMissingParent: string[] = [];

    for (const surface of SURFACE_REGISTRY) {
      expect(surface.labelKey).toBeTruthy();
      expect(surface.descriptionKey).toBeTruthy();
      if (surface.placement === "panel") {
        if (!surface.parentId) {
          panelsWithoutParent.push(surface.id);
        }
      }
      if (surface.parentId) {
        if (!ids.has(surface.parentId)) {
          surfacesWithMissingParent.push(surface.id);
        }
      }
    }

    expect(panelsWithoutParent).toEqual([]);
    expect(surfacesWithMissingParent).toEqual([]);
    expect(new Set(semanticIds).size).toBe(semanticIds.length);
  });
});
