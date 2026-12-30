import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState, type ReactElement, type ReactNode } from "react";

import { runtimeApiClient } from "@/api/client";
import type { components } from "@/api/types";
import { readAuthSessionGeneration } from "@/app/auth/authSession";
import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import { AlertDialogProvider } from "@/app/providers/AlertDialogProvider";
import { LiveAnnouncerProvider } from "@/app/providers/LiveAnnouncerProvider";
import { ToastProvider } from "@/app/providers/ToastProvider";
import * as problemFramingFeature from "@/features/problemFraming";
import {
  createComposerDraftRepository,
  type ComposerDraftDatabasePort,
  type ComposerDraftRecord,
  type ComposerDraftSaveResult,
} from "@/features/composer/state/composerDraftRepository";
import { useComposerDraftStore } from "@/features/composer/state/useComposerDraftStore";
import * as runsFeature from "@/features/runs";
import { candidateCapacityPacketFixture } from "@/test/fixtures/candidateCapacity";
import { renderRouteWithProviders } from "@/test/routes";

const {
  composerLabelMock,
  composerLocale,
  composerTMock,
  composerUkTMock,
  deleteComposerDraftMock,
  loadComposerDraftMock,
  saveComposerDraftChangesMock,
  saveComposerDraftMock,
  useAuthzMock,
  useMaybeAuthzMock,
  useArtifactContentMock,
  useCapabilitiesMock,
  useLaunchNlRunMock,
  useLaunchRunMock,
  useLlmProfilesMock,
  useRunDetailsMock,
} = vi.hoisted(() => ({
  composerLabelMock: vi.fn(
    (_namespace: string, value: string | null | undefined, fallback: string) =>
      fallback ?? value ?? "",
  ),
  composerLocale: { current: "en" as "en" | "uk" },
  composerTMock: vi.fn((key: string, payload?: Record<string, unknown>) => {
    if (key === "pages.composer.artifactIdInvalid") {
      return "Use sha256: followed by exactly 64 hexadecimal characters.";
    }
    return payload ? `${key}:${JSON.stringify(payload)}` : key;
  }),
  composerUkTMock: vi.fn((key: string, payload?: Record<string, unknown>) => {
    if (key === "pages.composer.runBudgetScope.limitedBudgetRequired") {
      return "UK: enter the explicit run budget";
    }
    return payload ? `${key}:${JSON.stringify(payload)}` : key;
  }),
  deleteComposerDraftMock: vi.fn(),
  loadComposerDraftMock: vi.fn(),
  saveComposerDraftChangesMock: vi.fn(),
  saveComposerDraftMock: vi.fn(),
  useAuthzMock: vi.fn(),
  useMaybeAuthzMock: vi.fn(),
  useArtifactContentMock: vi.fn(),
  useCapabilitiesMock: vi.fn(),
  useLaunchNlRunMock: vi.fn(),
  useLaunchRunMock: vi.fn(),
  useLlmProfilesMock: vi.fn(),
  useRunDetailsMock: vi.fn(),
}));

vi.mock("@/api/hooks/useArtifactContent", () => ({
  useArtifactContent: (...args: unknown[]) => useArtifactContentMock(...args),
}));

vi.mock("@/api/hooks/useCapabilities", () => ({
  useCapabilities: (...args: unknown[]) => useCapabilitiesMock(...args),
}));

vi.mock("@/api/hooks/useLlmProfiles", () => ({
  useLlmProfiles: (...args: unknown[]) => useLlmProfilesMock(...args),
}));

vi.mock("@/api/hooks/useLaunchRun", () => ({
  useLaunchRun: (...args: unknown[]) => useLaunchRunMock(...args),
}));

vi.mock("@/api/hooks/useLaunchNlRun", () => ({
  useLaunchNlRun: (...args: unknown[]) => useLaunchNlRunMock(...args),
}));

vi.mock("@/api/hooks/useRunDetails", async () => {
  const actual = await vi.importActual<
    typeof import("@/api/hooks/useRunDetails")
  >("@/api/hooks/useRunDetails");
  return {
    ...actual,
    useRunDetails: (...args: unknown[]) => useRunDetailsMock(...args),
  };
});

vi.mock("@/app/authz/AuthzProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/app/authz/AuthzProvider")
  >("@/app/authz/AuthzProvider");
  return {
    ...actual,
    useAuthz: () => useAuthzMock(),
    useMaybeAuthz: () => useMaybeAuthzMock(),
  };
});

vi.mock("@/app/providers/FeatureFlagProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/app/providers/FeatureFlagProvider")
  >("@/app/providers/FeatureFlagProvider");
  const { DEFAULT_FEATURE_FLAGS } = await vi.importActual<
    typeof import("@/shared/lib/featureFlags")
  >("@/shared/lib/featureFlags");
  return {
    ...actual,
    // Route behavior starts from the settled default feature projection.
    FeatureFlagProvider: ({ children }: { children: ReactNode }) => children,
    useFeatureFlag: (key: Parameters<typeof actual.useFeatureFlag>[0]) =>
      DEFAULT_FEATURE_FLAGS[key],
    useFeatureFlags: () =>
      ({ flags: DEFAULT_FEATURE_FLAGS }) as ReturnType<
        typeof actual.useFeatureFlags
      >,
  };
});

vi.mock("@/features/composer/state/composerDraftRepository", async () => {
  const actual = await vi.importActual<
    typeof import("@/features/composer/state/composerDraftRepository")
  >("@/features/composer/state/composerDraftRepository");
  return {
    ...actual,
    buildComposerDraftKey: (mode: string, fromRunId: string | null) =>
      `${mode}:${fromRunId ?? "new"}`,
    deleteComposerDraft: (...args: unknown[]) =>
      deleteComposerDraftMock(...args),
    loadComposerDraft: (...args: unknown[]) => loadComposerDraftMock(...args),
    loadComposerDraftResult: (...args: unknown[]) =>
      Promise.resolve(loadComposerDraftMock(...args)).then((result) => {
        if (
          typeof result === "object" &&
          result !== null &&
          "status" in result
        ) {
          return result;
        }
        return result === null
          ? { status: "missing" as const }
          : { status: "found" as const, draft: result };
      }),
    mergeComposerDraftValues: actual.mergeComposerDraftValues,
    saveComposerDraftChanges: (...args: unknown[]) =>
      saveComposerDraftChangesMock(...args),
  };
});

vi.mock("@/shared/i18n/LocaleProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/shared/i18n/LocaleProvider")
  >("@/shared/i18n/LocaleProvider");
  return {
    ...actual,
    useI18n: () => ({
      label: composerLabelMock,
      locale: composerLocale.current,
      t: composerLocale.current === "uk" ? composerUkTMock : composerTMock,
    }),
  };
});

import LaunchRunPage from "@/features/composer/routes/LaunchRunPage";

const VALID_ARTIFACT_ID = `sha256:${"a".repeat(64)}`;

function renderLaunchRunPage(
  initialEntry = "/compose",
  element: ReactElement = <LaunchRunPage />,
  options: { enforceWorkspaceBoundary?: boolean } = {},
) {
  const routedElement =
    options.enforceWorkspaceBoundary === false ? (
      element
    ) : (
      <WorkspaceBoundary workspaceKey="scenarioComposer">
        {element}
      </WorkspaceBoundary>
    );
  const routedElementWithInteractiveProviders = (
    <LiveAnnouncerProvider>
      <ToastProvider>
        <AlertDialogProvider>{routedElement}</AlertDialogProvider>
      </ToastProvider>
    </LiveAnnouncerProvider>
  );
  return renderRouteWithProviders({
    element: routedElementWithInteractiveProviders,
    path: "/compose",
    initialEntry,
    extraRoutes: [
      {
        path: "/runs/:runId/overview",
        element: <div>Run detail page</div>,
      },
      {
        path: "/runs/new-s2-run/overview",
        element: <div>New S2 run overview</div>,
      },
    ],
  });
}

function ComposerIdentityRerenderHarness() {
  const [, rerender] = useState(0);
  return (
    <>
      <button type="button" onClick={() => rerender((value) => value + 1)}>
        Refresh identity
      </button>
      <LaunchRunPage />
    </>
  );
}

function ComposerLocaleRerenderHarness() {
  const [locale, setLocale] = useState<"en" | "uk">("en");
  return (
    <>
      <button
        type="button"
        onClick={() => {
          composerLocale.current = "uk";
          setLocale("uk");
        }}
      >
        Switch locale to Ukrainian
      </button>
      <LaunchRunPage />
    </>
  );
}

function deferred<Value>() {
  let resolve: (value: Value) => void = () => undefined;
  const promise = new Promise<Value>((resolvePromise) => {
    resolve = resolvePromise;
  });
  return { promise, resolve };
}

function createDraftStorage() {
  const records = new Map<string, unknown>();
  const put = vi.fn(async (record: { envelope: unknown; key: string }) => {
    records.set(record.key, structuredClone(record));
  });
  const get = async (key: string) => structuredClone(records.get(key));
  let tail = Promise.resolve();
  const update: NonNullable<ComposerDraftDatabasePort["update"]> = (
    key,
    decide,
  ) => {
    const operation = tail.then(async () => {
      const decision = decide(await get(key));
      if ("nextEnvelope" in decision) {
        await put({ key, envelope: decision.nextEnvelope });
      }
      return decision.result;
    });
    tail = operation.then(
      () => undefined,
      () => undefined,
    );
    return operation;
  };
  const database = {
    delete: async (key: string) => {
      records.delete(key);
    },
    get,
    put,
    update,
  };
  return {
    open: () => createComposerDraftRepository({ database }),
    bytes: () => JSON.stringify([...records.values()]),
    put,
  };
}

function savedNaturalLanguageDraft(
  nlRequest = "Previously saved request",
  domainHint = "energy",
): ComposerDraftRecord {
  return {
    fromRunId: null,
    key: "nl:new",
    mode: "nl",
    updatedAt: 1_710_000_000_000,
    values: {
      nlRequest,
      executionIntent: "",
      domainHint,
      selectedLlmModels: ["openai_primary"],
      maxParallelModels: 2,
      runBudgetUsd: "",
      runBudgetScope: "",
      boundedCandidateExperiment: false,
      perModelBudgetUsd: "",
      maxIterations: 3,
      checkpointPolicy: "strict",
      nlDataSourceRef: "",
      nlDataSourceProfileSha256: "",
      valueDataProfileArtifactId: "",
      valueDataProfileSha256: "",
      valueDataUnitId: "",
      modelSpecArtifactId: "",
      modelSpecProfileSha256: "",
      policySpecArtifactId: "",
      policySpecProfileSha256: "",
      calibrationRuleArtifactId: "",
      calibrationRuleProfileSha256: "",
      expectedOutputs: [
        { kind: "decision_packet", description: "Saved decision packet" },
      ],
      governanceConstraints: [
        { scope: "legal", rule: "Keep legal review", severity: "blocker" },
      ],
    },
  };
}

const FRAMING_PROFILE_HASH = `sha256:${"f".repeat(64)}`;
const FRAMING_SCOPE_HASH = `sha256:${"e".repeat(64)}`;
const FRAMING_POINTER = {
  caseId: "case-composer-1",
  frameId: "eligible-reach",
  frameScopeRef: FRAMING_SCOPE_HASH,
  revisionRef: {
    artifact_id: "framing-revision-1",
    kind: "polisyos.problem_framing.revision.v2",
    manifest_profile_sha256: FRAMING_PROFILE_HASH,
    media_type: "application/json",
  },
};

function savedFramedNaturalLanguageDraft(): ComposerDraftRecord {
  return {
    ...savedNaturalLanguageDraft("Restore the income support policy."),
    problemFramingSelection: FRAMING_POINTER,
  };
}

function restoredProblemFramingReadback(): components["schemas"]["ProblemFramingReadback"] {
  return {
    frame_scope_refs: { [FRAMING_POINTER.frameId]: FRAMING_SCOPE_HASH },
    revision: {
      actor_subject: "reviewer-a",
      cell_id: "cell-a",
      change: "initial",
      created_at: "2026-12-15T12:00:00Z",
      original_language: "en",
      original_question: "Restore the income support policy.",
      revision_number: 1,
      rule_version: "polisyos.problem_framing.explicit_scope.v2",
      schema_version: "polisyos.problem_framing.revision.v2",
      submission: {
        case_context: {
          answers: [],
          billing_status: "unrun",
          schema_version: "polisyos.problem_framing.case.v2",
          case_id: FRAMING_POINTER.caseId,
          compiler_model: "policyos-framing-local-v1",
          producer_kind: "local_simulation",
          status: "candidate_unverified",
          targets: [],
        },
        frames: [
          {
            constraints: [],
            domain: "public finance",
            evidence_leads: [],
            evidence_needs: [],
            frame_id: FRAMING_POINTER.frameId,
            jurisdiction_time: {
              as_of: "2026-12-15",
              data_time: "2026-12-15",
              policy_time: "2026-12-15",
              region: "example jurisdiction",
              valid_time: "2026-12-15",
            },
            objectives: [],
            outcome: {
              direction: "increase",
              estimand: "Change in eligible reach",
              measurement_unit: "people",
              metric_id: "eligible_reach",
              target_variable: "eligible_reach",
            },
            problem_statement: "Increase the reach of income support.",
            source_excerpt: "Restore the income support policy.",
            target_population: [],
            unknowns: [],
          },
        ],
        language: "en",
        question: "Restore the income support policy.",
      },
      tenant_id: "tenant-a",
    },
    revision_ref: FRAMING_POINTER.revisionRef,
  } as unknown as components["schemas"]["ProblemFramingReadback"];
}

function measuredProblemFramingReadback(
  revisionRef: components["schemas"]["ArtifactRef-Output"],
  frameScopeRef: string,
  question: string,
  frameId: string,
): components["schemas"]["ProblemFramingReadback"] {
  const base = restoredProblemFramingReadback();
  const baseFrame = base.revision.submission.frames[0];
  if (!baseFrame) throw new Error("Fixture must carry a framing candidate");
  const { case_context: _caseContext, ...submission } =
    base.revision.submission;
  const profile: components["schemas"]["CapacityFramingProfile-Output"] = {
    evidence: { coverage: "17" },
    input_ports_ref: {
      artifact_id: "model-input-ports-1",
      kind: "ir.model_input_port_declaration",
      manifest_profile_sha256: `sha256:${"d".repeat(64)}`,
      media_type: "application/json",
    },
    known_at: "2026-12-15T12:00:00Z",
    model_artifact_id: `sha256:${"f".repeat(64)}`,
    observed_inputs: {
      households: {
        artifact_id: "measured-input-1",
        kind: "catalog.scoped_measurement_occurrence",
        manifest_profile_sha256: `sha256:${"e".repeat(64)}`,
        media_type: "application/json",
      },
    },
    outcome_path: [[0, "population", "baseline"]],
    protected_minimum: "0",
    world_scope: "national",
  };

  return {
    frame_scope_refs: { [frameId]: frameScopeRef },
    revision: {
      ...base.revision,
      actor_subject: "reviewer-a",
      original_question: question,
      submission: {
        ...submission,
        frames: [
          { ...baseFrame, capacity_profile: profile, frame_id: frameId },
        ],
        question,
      },
    },
    revision_ref: revisionRef,
  };
}

function measuredReplayEntry(packet: components["schemas"]["RunPaperPacket"]) {
  const replayPins = packet.replay_pins;
  return `/compose?${new URLSearchParams({
    mode: "nl",
    fromRun: packet.run.run_id,
    reopenMeasured: "1",
    manifest_artifact_id: replayPins.manifest_artifact_id,
    manifest_schema_version: replayPins.manifest_schema_version,
    paper_projection_rule_version: replayPins.paper_projection_rule_version,
    paper_projection_hash: replayPins.paper_projection_hash,
  }).toString()}`;
}

function mockMeasuredReplayReaders() {
  const packet = candidateCapacityPacketFixture();
  if (packet.case_record.availability !== "candidate_capacity") {
    throw new Error("Fixture must carry the candidate capacity case arm");
  }
  const caseRecord = packet.case_record;
  packet.case_record = {
    ...caseRecord,
    measurement_basis: {
      ...caseRecord.measurement_basis,
      mode: "declared_inputs_matched",
      measured_input_count: 1,
    },
  };
  const framing = {
    frameId: "locally-measured-capacity",
    frameScopeRef: caseRecord.frame_scope_ref,
    question: "Model locally measured capacity with its stated limits.",
    revisionRef: caseRecord.framing_revision_ref,
  } as Awaited<ReturnType<typeof problemFramingFeature.loadMeasuredFraming>>;
  const paper = vi.spyOn(runsFeature, "useRunPaper").mockReturnValue({
    data: {
      packet,
      rawPacketBytes: new TextEncoder().encode(JSON.stringify(packet)),
    },
    error: null,
    isError: false,
    isFetching: false,
    isLoading: false,
  } as never);
  const framingRead = vi
    .spyOn(problemFramingFeature, "loadMeasuredFraming")
    .mockResolvedValue(framing);
  return { caseRecord, framing, framingRead, packet, paper };
}

describe("LaunchRunPage", () => {
  beforeEach(() => {
    composerLabelMock.mockClear();
    composerLocale.current = "en";
    composerTMock.mockClear();
    composerUkTMock.mockClear();
    useComposerDraftStore.getState().reset();
    deleteComposerDraftMock.mockReset();
    deleteComposerDraftMock.mockResolvedValue(true);
    loadComposerDraftMock.mockReset();
    loadComposerDraftMock.mockResolvedValue(null);
    saveComposerDraftMock.mockReset();
    saveComposerDraftMock.mockResolvedValue(true);
    saveComposerDraftChangesMock.mockReset();
    saveComposerDraftChangesMock.mockImplementation(
      async (
        scope: unknown,
        _baseline: unknown,
        draft: ComposerDraftRecord,
      ): Promise<ComposerDraftSaveResult> => {
        const saved = await saveComposerDraftMock(scope, draft);
        return saved
          ? { status: "saved", current: { status: "found", draft } }
          : { status: "unavailable" };
      },
    );
    useRunDetailsMock.mockReset();
    useRunDetailsMock.mockReturnValue({});
    useAuthzMock.mockReset();
    useAuthzMock.mockReturnValue({
      status: "ready",
      user: {
        tenant_id: "tenant-a",
        cell_id: "cell-a",
        user_id: "reviewer-a",
      },
    });
    useMaybeAuthzMock.mockReset();
    useMaybeAuthzMock.mockImplementation(() => {
      const authz = useAuthzMock();
      const permissions = new Set(["runs.launch"]);
      const can = (permission: string) => permissions.has(permission);
      return {
        can,
        decision:
          authz.status === "ready"
            ? {
                can,
                isWorkspaceAllowed: (workspaceKey: string) =>
                  workspaceKey === "scenarioComposer" && can("runs.launch"),
                kind: "verified",
              }
            : { kind: "unknown" },
        errorKind: null,
        status: authz.status,
        user: authz.user,
      };
    });
    useArtifactContentMock.mockReset();
    useArtifactContentMock.mockReturnValue({
      data: undefined,
      error: null,
      isError: false,
      isLoading: false,
    });
    useCapabilitiesMock.mockReset();
    useCapabilitiesMock.mockReturnValue({
      data: {
        constraints: {
          max_nl_iterations: 4,
          max_parallel_models: 3,
        },
        fallback_rules: {
          execution_policy: {
            auto_materialization: true,
            multimodel_nl: true,
            producer_ref: "runtime/http/services/_control_contracts.py",
            required_preflight: true,
          },
        },
        features: [],
      },
    });
    useLlmProfilesMock.mockReset();
    useLlmProfilesMock.mockReturnValue({
      data: {
        profiles: [
          {
            base_url: "https://api.openai.test/v1",
            description: "Primary reasoning model",
            display_name: "GPT-5.4",
            enabled: true,
            input_cost_per_mtoken_usd: 0.4,
            model_id: "openai/gpt-5.4",
            output_cost_per_mtoken_usd: 1.2,
            profile_id: "openai_primary",
            provider: "openai",
          },
          {
            base_url: "https://proxy.gonka.test/v1",
            description: "Same model identifier at another recipient",
            display_name: "GPT-5.4",
            enabled: true,
            input_cost_per_mtoken_usd: null,
            model_id: "openai/gpt-5.4",
            output_cost_per_mtoken_usd: null,
            profile_id: "gonka_alternative",
            provider: "gonka",
          },
        ],
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useLaunchRunMock.mockReset();
    useLaunchRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate: vi.fn(),
    });
    useLaunchNlRunMock.mockReset();
    useLaunchNlRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate: vi.fn(),
      recovery: { data: null, error: null },
    });
  });

  it("renders fixed composer chrome without discovery capability tiles", () => {
    renderLaunchRunPage();

    expect(screen.getByTestId("composer-page")).toBeInTheDocument();
    expect(
      screen.queryByTestId("composer-capability-tiles"),
    ).not.toBeInTheDocument();
  });

  it("keeps the composer closed until workspace authorization is ready", () => {
    useAuthzMock.mockReturnValue({ status: "loading", user: undefined });

    renderLaunchRunPage();

    expect(
      screen.getByText("shell.header.workspaceAccessChecking"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("composer-page")).not.toBeInTheDocument();
    expect(loadComposerDraftMock).not.toHaveBeenCalled();
  });

  it("preserves edits made while the scoped saved draft is loading", async () => {
    const load = deferred<ComposerDraftRecord | null>();
    loadComposerDraftMock.mockReturnValue(load.promise);
    const user = userEvent.setup();
    renderLaunchRunPage();
    expect(loadComposerDraftMock).toHaveBeenCalledWith(
      { tenantId: "tenant-a", userId: "reviewer-a" },
      "nl:new",
    );

    const brief = screen.getByTestId("composer-nl-brief");
    expect(brief).toBeEnabled();
    await user.click(brief);
    await user.type(brief, "Typed during hydration");
    expect(loadComposerDraftMock).toHaveBeenCalledTimes(1);
    expect(brief).toHaveValue("Typed during hydration");

    await act(async () => {
      load.resolve(savedNaturalLanguageDraft());
      await Promise.resolve();
    });

    expect(brief).toHaveValue("Typed during hydration");
    expect(screen.getByLabelText("pages.composer.domainHint")).toHaveValue(
      "energy",
    );
    await waitFor(() => expect(saveComposerDraftMock).toHaveBeenCalledTimes(1));
    expect(saveComposerDraftMock).toHaveBeenCalledWith(
      { tenantId: "tenant-a", userId: "reviewer-a" },
      expect.objectContaining({
        fromRunId: null,
        key: "nl:new",
        mode: "nl",
        values: expect.objectContaining({
          domainHint: "energy",
          nlRequest: "Typed during hydration",
        }),
      }),
    );
    await waitFor(() => {
      expect(
        useComposerDraftStore.getState().drafts["nl:new"]?.values,
      ).toMatchObject({
        domainHint: "energy",
        nlRequest: "Typed during hydration",
      });
    });
  });

  it("keeps a textarea change when draft hydration resolves in the same event turn", async () => {
    const load = deferred<ComposerDraftRecord | null>();
    loadComposerDraftMock.mockReturnValue(load.promise);
    renderLaunchRunPage();

    const brief = screen.getByTestId("composer-nl-brief");
    fireEvent.change(brief, {
      target: { value: "Filled before hydration reply" },
    });
    await act(async () => {
      load.resolve(savedNaturalLanguageDraft());
      await Promise.resolve();
    });

    expect(brief).toHaveValue("Filled before hydration reply");
    await waitFor(() => expect(saveComposerDraftMock).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.getByText("pages.composer.draftSaved")).toBeVisible(),
    );
    expect(saveComposerDraftMock).toHaveBeenCalledWith(
      { tenantId: "tenant-a", userId: "reviewer-a" },
      expect.objectContaining({
        fromRunId: null,
        key: "nl:new",
        mode: "nl",
        values: expect.objectContaining({
          domainHint: "energy",
          nlRequest: "Filled before hydration reply",
        }),
      }),
    );
  });

  it("keeps a pre-hydration output edit attached to its kind after stored reorder", async () => {
    const load = deferred<unknown>();
    const loadedDraft: ComposerDraftRecord = {
      ...savedNaturalLanguageDraft(),
      values: {
        ...savedNaturalLanguageDraft().values,
        expectedOutputs: [
          {
            description: "Untouched governance description",
            kind: "governance_summary",
          },
          {
            description: "Saved decision description",
            kind: "decision_packet",
          },
        ],
      },
    };
    loadComposerDraftMock.mockReturnValue(load.promise);
    const user = userEvent.setup();
    renderLaunchRunPage();
    const visibleDescriptions = screen.getAllByPlaceholderText(
      "pages.composer.expectedOutputDescriptionPlaceholder",
    );
    expect(visibleDescriptions[0]).toHaveValue(
      "pages.composer.defaults.decisionPacketDescription",
    );
    await user.clear(visibleDescriptions[0]!);
    await user.type(visibleDescriptions[0]!, "Edited decision description");

    await act(async () => {
      load.resolve({ status: "found", draft: loadedDraft });
      await Promise.resolve();
    });

    const hydratedDescriptions = screen.getAllByPlaceholderText(
      "pages.composer.expectedOutputDescriptionPlaceholder",
    );
    expect(hydratedDescriptions[0]).toHaveValue(
      "Untouched governance description",
    );
    expect(hydratedDescriptions[1]).toHaveValue("Edited decision description");
    await waitFor(() => expect(saveComposerDraftMock).toHaveBeenCalledTimes(1));
    expect(saveComposerDraftMock).toHaveBeenCalledWith(
      { tenantId: "tenant-a", userId: "reviewer-a" },
      expect.objectContaining({
        key: "nl:new",
        values: expect.objectContaining({
          expectedOutputs: [
            {
              description: "Untouched governance description",
              kind: "governance_summary",
            },
            {
              description: "Edited decision description",
              kind: "decision_packet",
            },
          ],
        }),
      }),
    );
  });

  it("keeps an appended output visible and saves it after missing-draft hydration", async () => {
    const load = deferred<unknown>();
    loadComposerDraftMock.mockReturnValue(load.promise);
    const user = userEvent.setup();
    renderLaunchRunPage();

    expect(
      screen.getAllByPlaceholderText(
        "pages.composer.expectedOutputKindPlaceholder",
      ),
    ).toHaveLength(2);
    await user.click(
      screen.getByRole("button", { name: "pages.composer.addOutput" }),
    );
    let kinds = screen.getAllByPlaceholderText(
      "pages.composer.expectedOutputKindPlaceholder",
    );
    let descriptions = screen.getAllByPlaceholderText(
      "pages.composer.expectedOutputDescriptionPlaceholder",
    );
    expect(kinds).toHaveLength(3);
    await user.type(kinds[2]!, "policy_metric");
    await user.type(descriptions[2]!, "Added during hydration");

    await act(async () => {
      load.resolve({ status: "missing" });
      await Promise.resolve();
    });

    kinds = screen.getAllByPlaceholderText(
      "pages.composer.expectedOutputKindPlaceholder",
    );
    descriptions = screen.getAllByPlaceholderText(
      "pages.composer.expectedOutputDescriptionPlaceholder",
    );
    expect(kinds).toHaveLength(3);
    expect(kinds[2]).toHaveValue("policy_metric");
    expect(descriptions[2]).toHaveValue("Added during hydration");

    await waitFor(() => expect(saveComposerDraftMock).toHaveBeenCalledTimes(1));
    const savedDraft = saveComposerDraftMock.mock.calls[0]?.[1] as
      | ComposerDraftRecord
      | undefined;
    expect(savedDraft?.values.expectedOutputs).toHaveLength(3);
    expect(savedDraft?.values.expectedOutputs[2]).toEqual({
      description: "Added during hydration",
      kind: "policy_metric",
    });
  });

  it("does not autosave when an edited row cannot be matched to stored rows", async () => {
    const loadedDraft: ComposerDraftRecord = {
      ...savedNaturalLanguageDraft(),
      values: {
        ...savedNaturalLanguageDraft().values,
        governanceConstraints: [
          { rule: "Saved legal rule", scope: "legal", severity: "blocker" },
          { rule: "Saved budget rule", scope: "budget", severity: "warning" },
        ],
      },
    };
    loadComposerDraftMock.mockResolvedValue({
      status: "found",
      draft: loadedDraft,
    });
    const user = userEvent.setup();
    renderLaunchRunPage();
    const firstRule = screen.getAllByPlaceholderText(
      "pages.composer.constraintRulePlaceholder",
    )[0]!;
    await user.clear(firstRule);
    await user.type(firstRule, "Edited legal rule");

    await waitFor(() =>
      expect(
        screen.getAllByPlaceholderText(
          "pages.composer.constraintRulePlaceholder",
        )[0],
      ).toHaveValue("Saved legal rule"),
    );
    expect(
      screen.getAllByPlaceholderText(
        "pages.composer.constraintRulePlaceholder",
      )[1],
    ).toHaveValue("Saved budget rule");
    await act(async () => {
      await new Promise((resolve) => window.setTimeout(resolve, 450));
    });
    expect(saveComposerDraftMock).not.toHaveBeenCalled();
  });

  it("does not autosave over a draft when its stored record is unavailable", async () => {
    loadComposerDraftMock.mockResolvedValue({ status: "unavailable" });
    const user = userEvent.setup();
    const rendered = renderLaunchRunPage();
    await waitFor(() => expect(loadComposerDraftMock).toHaveBeenCalledTimes(1));
    await act(async () => {
      await Promise.resolve();
    });
    await user.type(screen.getByTestId("composer-nl-brief"), "Keep local text");

    await act(async () => {
      await new Promise((resolve) => window.setTimeout(resolve, 450));
    });
    expect(saveComposerDraftMock).not.toHaveBeenCalled();
    rendered.unmount();
    expect(saveComposerDraftChangesMock).not.toHaveBeenCalled();
  });

  it("merges a departing pre-hydration edit without acknowledging a later owner", async () => {
    const initialLoad = deferred<ComposerDraftRecord | null>();
    const pendingMerge = deferred<boolean>();
    loadComposerDraftMock
      .mockReturnValueOnce(initialLoad.promise)
      .mockResolvedValueOnce(
        savedNaturalLanguageDraft("Second owner saved request", "custom"),
      );
    saveComposerDraftMock.mockReturnValueOnce(pendingMerge.promise);
    const user = userEvent.setup();
    const departingOwner = renderLaunchRunPage();
    await user.type(
      screen.getByTestId("composer-nl-brief"),
      "Typed before leaving",
    );

    departingOwner.unmount();

    expect(saveComposerDraftMock).not.toHaveBeenCalled();

    const currentOwner = renderLaunchRunPage();
    expect(
      await screen.findByDisplayValue("Second owner saved request"),
    ).toBeInTheDocument();
    expect(
      useComposerDraftStore.getState().drafts["nl:new"]?.values,
    ).toMatchObject({
      domainHint: "custom",
      nlRequest: "Second owner saved request",
    });

    const oldDraft = savedNaturalLanguageDraft("Old owner result");
    await act(async () => {
      initialLoad.resolve(oldDraft);
      await Promise.resolve();
    });
    expect(saveComposerDraftChangesMock).toHaveBeenCalledExactlyOnceWith(
      { tenantId: "tenant-a", userId: "reviewer-a" },
      { status: "found", draft: oldDraft },
      expect.objectContaining({
        fromRunId: null,
        key: "nl:new",
        mode: "nl",
        values: expect.objectContaining({ nlRequest: "Typed before leaving" }),
      }),
      expect.objectContaining({ nlRequest: "" }),
    );
    await act(async () => {
      pendingMerge.resolve(true);
      await Promise.resolve();
    });

    expect(
      useComposerDraftStore.getState().drafts["nl:new"]?.values,
    ).toMatchObject({
      domainHint: "custom",
      nlRequest: "Second owner saved request",
    });
    expect(screen.getByTestId("composer-nl-brief")).toHaveValue(
      "Second owner saved request",
    );
    currentOwner.unmount();
  });

  it("writes only the locally edited output field when leaving before hydration", async () => {
    const initialLoad = deferred<ComposerDraftRecord | null>();
    const pendingMerge = deferred<boolean>();
    const retainedDraft = {
      ...savedNaturalLanguageDraft(),
      values: {
        ...savedNaturalLanguageDraft().values,
        expectedOutputs: [
          { description: "Saved decision output", kind: "decision_packet" },
          {
            description: "Retained governance output",
            kind: "governance_summary",
          },
        ],
      },
    } satisfies ComposerDraftRecord;
    loadComposerDraftMock
      .mockReturnValueOnce(initialLoad.promise)
      .mockResolvedValueOnce(retainedDraft);
    saveComposerDraftMock.mockReturnValueOnce(pendingMerge.promise);
    const user = userEvent.setup();
    const departingOwner = renderLaunchRunPage();
    const firstDescription = screen.getAllByPlaceholderText(
      "pages.composer.expectedOutputDescriptionPlaceholder",
    )[0]!;
    await user.clear(firstDescription);
    await user.type(firstDescription, "Edited decision output");

    departingOwner.unmount();

    const currentOwner = renderLaunchRunPage();
    expect(
      await screen.findByDisplayValue("Retained governance output"),
    ).toBeInTheDocument();
    await act(async () => {
      initialLoad.resolve(retainedDraft);
      await Promise.resolve();
    });
    expect(saveComposerDraftChangesMock).toHaveBeenCalledExactlyOnceWith(
      { tenantId: "tenant-a", userId: "reviewer-a" },
      { status: "found", draft: retainedDraft },
      expect.objectContaining({
        key: "nl:new",
        mode: "nl",
        values: expect.objectContaining({
          expectedOutputs: [
            { description: "Edited decision output", kind: "decision_packet" },
            {
              description: "Retained governance output",
              kind: "governance_summary",
            },
          ],
        }),
      }),
      expect.any(Object),
    );
    await act(async () => {
      pendingMerge.resolve(true);
      await Promise.resolve();
    });
    expect(
      useComposerDraftStore.getState().drafts["nl:new"]?.values,
    ).toMatchObject({
      expectedOutputs: retainedDraft.values.expectedOutputs,
    });
    currentOwner.unmount();
  });

  it("does not write an untouched saved draft after field-array mount notifications", async () => {
    const load = deferred<ComposerDraftRecord | null>();
    loadComposerDraftMock.mockReturnValue(load.promise);
    renderLaunchRunPage();

    await act(async () => {
      load.resolve(savedNaturalLanguageDraft());
      await Promise.resolve();
    });
    expect(screen.getByTestId("composer-nl-brief")).toHaveValue(
      "Previously saved request",
    );

    await act(async () => {
      await new Promise((resolve) => window.setTimeout(resolve, 450));
    });

    expect(saveComposerDraftMock).not.toHaveBeenCalled();
    expect(
      useComposerDraftStore.getState().drafts["nl:new"]?.values,
    ).toMatchObject({ nlRequest: "Previously saved request" });
  });

  it("flushes a merged draft when leaving before its debounce", async () => {
    const load = deferred<ComposerDraftRecord | null>();
    loadComposerDraftMock.mockReturnValue(load.promise);
    const user = userEvent.setup();
    const rendered = renderLaunchRunPage();
    const brief = screen.getByTestId("composer-nl-brief");
    await user.type(brief, "Typed during hydration");

    await act(async () => {
      load.resolve(savedNaturalLanguageDraft());
      await Promise.resolve();
    });
    expect(brief).toHaveValue("Typed during hydration");
    expect(saveComposerDraftMock).not.toHaveBeenCalled();
    expect(
      screen.getByText("pages.composer.unsavedChanges"),
    ).toBeInTheDocument();

    rendered.unmount();

    expect(saveComposerDraftMock).toHaveBeenCalledWith(
      { tenantId: "tenant-a", userId: "reviewer-a" },
      expect.objectContaining({
        fromRunId: null,
        key: "nl:new",
        mode: "nl",
        values: expect.objectContaining({
          domainHint: "energy",
          nlRequest: "Typed during hydration",
        }),
      }),
    );
  });

  it("does not acknowledge a scoped save after its workspace owner unmounts", async () => {
    const initialLoad = deferred<ComposerDraftRecord | null>();
    const pendingSave = deferred<boolean>();
    loadComposerDraftMock.mockReturnValueOnce(initialLoad.promise);
    saveComposerDraftMock.mockReturnValue(pendingSave.promise);
    const firstUser = userEvent.setup();
    const firstOwner = renderLaunchRunPage();

    await act(async () => {
      initialLoad.resolve(null);
      await Promise.resolve();
    });
    await firstUser.type(
      screen.getByTestId("composer-nl-brief"),
      "Owned by the first workspace",
    );
    await waitFor(() => expect(saveComposerDraftMock).toHaveBeenCalled());
    expect(saveComposerDraftMock).toHaveBeenCalledWith(
      { tenantId: "tenant-a", userId: "reviewer-a" },
      expect.objectContaining({
        fromRunId: null,
        key: "nl:new",
        mode: "nl",
        values: expect.objectContaining({
          nlRequest: "Owned by the first workspace",
        }),
      }),
    );

    firstOwner.unmount();
    const secondOwner = renderLaunchRunPage();
    await waitFor(() => expect(loadComposerDraftMock).toHaveBeenCalledTimes(2));
    expect(useComposerDraftStore.getState().drafts).toEqual({});

    await act(async () => {
      pendingSave.resolve(true);
      await Promise.resolve();
    });

    expect(useComposerDraftStore.getState().drafts).toEqual({});
    expect(
      screen.queryByText("pages.composer.restoredDraftTitle"),
    ).not.toBeInTheDocument();
    secondOwner.unmount();
  });

  it("flushes the departing tenant before a same-mounted owner changes", async () => {
    const tenantALoad = deferred<ComposerDraftRecord | null>();
    const tenantBLoad = deferred<ComposerDraftRecord | null>();
    const pendingSave = deferred<boolean>();
    loadComposerDraftMock
      .mockImplementationOnce(() => tenantALoad.promise)
      .mockImplementation(() => tenantBLoad.promise);
    saveComposerDraftMock.mockReturnValue(pendingSave.promise);
    const user = userEvent.setup();
    renderLaunchRunPage("/compose", <ComposerIdentityRerenderHarness />);

    await act(async () => {
      tenantALoad.resolve(null);
      await Promise.resolve();
    });
    const brief = screen.getByTestId("composer-nl-brief");
    await user.type(brief, "Tenant A draft before identity change");
    expect(saveComposerDraftMock).not.toHaveBeenCalled();

    useAuthzMock.mockReturnValue({
      status: "ready",
      user: {
        tenant_id: "tenant-b",
        cell_id: "cell-b",
        user_id: "reviewer-b",
      },
    });
    await user.click(screen.getByRole("button", { name: "Refresh identity" }));

    await waitFor(() => expect(loadComposerDraftMock).toHaveBeenCalledTimes(2));
    expect(loadComposerDraftMock).toHaveBeenNthCalledWith(
      2,
      { tenantId: "tenant-b", userId: "reviewer-b" },
      "nl:new",
    );
    expect(saveComposerDraftMock).toHaveBeenCalledTimes(1);
    expect(saveComposerDraftMock).toHaveBeenCalledWith(
      { tenantId: "tenant-a", userId: "reviewer-a" },
      expect.objectContaining({
        fromRunId: null,
        key: "nl:new",
        mode: "nl",
        values: expect.objectContaining({
          nlRequest: "Tenant A draft before identity change",
        }),
      }),
    );

    await act(async () => {
      tenantBLoad.resolve(null);
      pendingSave.resolve(true);
      await Promise.resolve();
    });

    expect(useComposerDraftStore.getState().drafts).toEqual({});
    expect(
      screen.queryByText("pages.composer.restoredDraftTitle"),
    ).not.toBeInTheDocument();
  });

  it("shows only the tenant of the current authenticated user", async () => {
    const user = userEvent.setup();
    const actor = {
      principal_type: "user",
      tenant_id: "tenant-a",
      user_id: "reviewer-a",
    };
    useAuthzMock.mockReturnValue({ status: "ready", user: actor });
    renderLaunchRunPage("/compose", <ComposerIdentityRerenderHarness />, {
      enforceWorkspaceBoundary: false,
    });
    const refresh = screen.getByRole("button", { name: "Refresh identity" });
    expect(screen.getByTestId("composer-tenant-context")).toHaveTextContent(
      "tenant-a",
    );

    useAuthzMock.mockReturnValue({ status: "error", user: actor });
    await user.click(refresh);
    expect(
      screen.queryByTestId("composer-tenant-context"),
    ).not.toBeInTheDocument();

    useAuthzMock.mockReturnValue({
      status: "ready",
      user: { ...actor, tenant_id: "tenant-b", user_id: "reviewer-b" },
    });
    await user.click(refresh);
    const tenant = screen.getByTestId("composer-tenant-context");
    expect(tenant).toHaveTextContent("tenant-b");
    expect(tenant).not.toHaveTextContent("tenant-a");
  });

  it("uses settled Authz scope for draft hydration and launch recovery", async () => {
    renderLaunchRunPage();

    await waitFor(() => {
      expect(loadComposerDraftMock).toHaveBeenCalledWith(
        { tenantId: "tenant-a", userId: "reviewer-a" },
        "nl:new",
      );
    });
    expect(useLaunchNlRunMock).toHaveBeenCalledWith({
      tenantId: "tenant-a",
      cellId: "cell-a",
      userId: "reviewer-a",
    });
  });

  it("clears a prior in-memory draft and avoids hydration while identity is unsettled", async () => {
    useComposerDraftStore.getState().upsertDraft({
      fromRunId: null,
      key: "nl:new",
      mode: "nl",
      updatedAt: 1_710_000_000_000,
      values: {
        checkpointPolicy: "strict",
        domainHint: "custom",
        executionIntent: "",
        expectedOutputs: [
          { description: "Decision packet", kind: "decision_packet" },
        ],
        governanceConstraints: [
          { rule: "legal review", scope: "legal", severity: "warning" },
        ],
        maxIterations: 3,
        maxParallelModels: 2,
        nlDataSourceRef: "",
        nlDataSourceProfileSha256: "",
        valueDataProfileArtifactId: "",
        valueDataProfileSha256: "",
        valueDataUnitId: "",
        modelSpecArtifactId: "",
        modelSpecProfileSha256: "",
        policySpecArtifactId: "",
        policySpecProfileSha256: "",
        calibrationRuleArtifactId: "",
        calibrationRuleProfileSha256: "",
        nlRequest: "",
        perModelBudgetUsd: "",
        runBudgetUsd: "",
        selectedLlmModels: [],
      },
    });
    useAuthzMock.mockReturnValue({ status: "loading", user: undefined });
    loadComposerDraftMock.mockReturnValue(new Promise(() => undefined));

    renderLaunchRunPage("/compose", <LaunchRunPage />, {
      enforceWorkspaceBoundary: false,
    });

    await waitFor(() => {
      expect(useComposerDraftStore.getState().drafts).toEqual({});
    });
    expect(loadComposerDraftMock).not.toHaveBeenCalled();
    expect(
      screen.queryByText("pages.composer.restoredDraftTitle"),
    ).not.toBeInTheDocument();
  });

  it("clears tenant A before tenant B rehydrates and rejects tenant A's late draft", async () => {
    const tenantALoad = deferred<unknown>();
    const tenantBLoad = deferred<unknown>();
    loadComposerDraftMock.mockImplementation(
      (draftScope: { userId: string }, _key: string) =>
        draftScope.userId === "reviewer-a"
          ? tenantALoad.promise
          : tenantBLoad.promise,
    );
    const tenantADraft = {
      ...useComposerDraftStore.getState().drafts["nl:new"],
      fromRunId: null,
      key: "nl:new",
      mode: "nl" as const,
      updatedAt: 1_710_000_000_000,
      values: {
        checkpointPolicy: "strict" as const,
        domainHint: "custom",
        executionIntent: "",
        expectedOutputs: [
          { description: "Decision packet", kind: "decision_packet" },
        ],
        governanceConstraints: [
          { rule: "legal review", scope: "legal", severity: "warning" },
        ],
        maxIterations: 3,
        maxParallelModels: 2,
        nlDataSourceRef: "",
        nlDataSourceProfileSha256: "",
        valueDataProfileArtifactId: "",
        valueDataProfileSha256: "",
        valueDataUnitId: "",
        modelSpecArtifactId: "",
        modelSpecProfileSha256: "",
        policySpecArtifactId: "",
        policySpecProfileSha256: "",
        calibrationRuleArtifactId: "",
        calibrationRuleProfileSha256: "",
        nlRequest: "",
        perModelBudgetUsd: "",
        runBudgetUsd: "",
        selectedLlmModels: [],
      },
    };
    const tenantBDraft = { ...tenantADraft, updatedAt: 1_710_000_000_001 };

    const user = userEvent.setup();
    renderLaunchRunPage("/compose", <ComposerIdentityRerenderHarness />);
    await waitFor(() => {
      expect(loadComposerDraftMock).toHaveBeenCalledWith(
        { tenantId: "tenant-a", userId: "reviewer-a" },
        "nl:new",
      );
    });
    useComposerDraftStore.getState().upsertDraft(tenantADraft);
    useAuthzMock.mockReturnValue({
      status: "ready",
      user: { tenant_id: "tenant-b", user_id: "reviewer-b" },
    });

    await user.click(screen.getByRole("button", { name: "Refresh identity" }));

    expect(useComposerDraftStore.getState().drafts).toEqual({});
    await waitFor(() => {
      expect(loadComposerDraftMock).toHaveBeenCalledWith(
        { tenantId: "tenant-b", userId: "reviewer-b" },
        "nl:new",
      );
    });
    await act(async () => {
      tenantALoad.resolve(tenantADraft);
      await Promise.resolve();
    });
    expect(useComposerDraftStore.getState().drafts).toEqual({});

    await act(async () => {
      tenantBLoad.resolve(tenantBDraft);
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(useComposerDraftStore.getState().drafts).toEqual({
        "nl:new": tenantBDraft,
      });
    });
  });

  it("clears tenant A restored form state before tenant B hydration resolves", async () => {
    const tenantBDraft = deferred<unknown>();
    const tenantADraft = {
      fromRunId: null,
      key: "nl:new",
      mode: "nl" as const,
      updatedAt: 1_710_000_000_000,
      values: {
        checkpointPolicy: "strict" as const,
        domainHint: "custom",
        executionIntent: "Tenant A intent",
        expectedOutputs: [
          { description: "Decision packet", kind: "decision_packet" },
        ],
        governanceConstraints: [
          { rule: "legal review", scope: "legal", severity: "warning" },
        ],
        maxIterations: 3,
        maxParallelModels: 2,
        nlDataSourceRef: "artifact-a",
        nlRequest: "Tenant A request",
        perModelBudgetUsd: "",
        runBudgetUsd: "",
        selectedLlmModels: ["openai_primary"],
      },
    };
    loadComposerDraftMock.mockImplementation(
      (draftScope: { userId: string }) =>
        draftScope.userId === "reviewer-a"
          ? Promise.resolve(tenantADraft)
          : tenantBDraft.promise,
    );

    const user = userEvent.setup();
    renderLaunchRunPage("/compose", <ComposerIdentityRerenderHarness />);
    expect(
      await screen.findByDisplayValue("Tenant A request"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.composer.restoredDraftTitle"),
    ).toBeInTheDocument();
    useAuthzMock.mockReturnValue({
      status: "ready",
      user: { tenant_id: "tenant-b", user_id: "reviewer-b" },
    });

    await user.click(screen.getByRole("button", { name: "Refresh identity" }));

    expect(
      screen.queryByDisplayValue("Tenant A request"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("pages.composer.restoredDraftTitle"),
    ).not.toBeInTheDocument();
    expect(useComposerDraftStore.getState().drafts).toEqual({});
    await waitFor(() => {
      expect(loadComposerDraftMock).toHaveBeenCalledWith(
        { tenantId: "tenant-b", userId: "reviewer-b" },
        "nl:new",
      );
    });
  });

  it("does not restore a deferred save after the operator discards the draft", async () => {
    const save = deferred<boolean>();
    saveComposerDraftMock.mockReturnValue(save.promise);
    const user = userEvent.setup();
    renderLaunchRunPage();

    await user.type(
      screen.getByTestId("composer-nl-brief"),
      "Discard this draft",
    );
    await waitFor(() => expect(saveComposerDraftMock).toHaveBeenCalled());
    await user.click(
      screen.getByRole("button", { name: "pages.composer.reset" }),
    );

    expect(useComposerDraftStore.getState().drafts).toEqual({});
    expect(
      screen.queryByText("pages.composer.draftSaving"),
    ).not.toBeInTheDocument();
    await act(async () => {
      save.resolve(true);
      await Promise.resolve();
    });
    expect(useComposerDraftStore.getState().drafts).toEqual({});
    expect(
      screen.queryByText("pages.composer.draftSaving"),
    ).not.toBeInTheDocument();
  });

  it("does not report a failed composer write as restored local state", async () => {
    saveComposerDraftMock.mockResolvedValue(false);
    const user = userEvent.setup();
    renderLaunchRunPage();

    await user.type(screen.getByTestId("composer-nl-brief"), "Do not persist");
    expect(
      await screen.findByText("pages.composer.draftSaveFailed"),
    ).toHaveAttribute("role", "status");
    expect(screen.getByText("pages.composer.unsavedChanges")).toBeVisible();
    expect(
      screen.queryByText("pages.composer.draftSaving"),
    ).not.toBeInTheDocument();

    expect(useComposerDraftStore.getState().drafts).toEqual({});
    expect(
      screen.queryByText("pages.composer.restoredDraftTitle"),
    ).not.toBeInTheDocument();
  });

  it("shows saving only while the current draft write is pending", async () => {
    const firstWrite = deferred<boolean>();
    const latestWrite = deferred<boolean>();
    saveComposerDraftMock
      .mockReturnValueOnce(firstWrite.promise)
      .mockReturnValueOnce(latestWrite.promise);
    const user = userEvent.setup();
    renderLaunchRunPage();

    const brief = screen.getByTestId("composer-nl-brief");
    await user.type(brief, "First draft revision");

    expect(screen.getByText("pages.composer.unsavedChanges")).toBeVisible();
    expect(
      screen.queryByText("pages.composer.draftSaving"),
    ).not.toBeInTheDocument();
    expect(saveComposerDraftChangesMock).not.toHaveBeenCalled();

    await waitFor(() =>
      expect(saveComposerDraftChangesMock).toHaveBeenCalledTimes(1),
    );
    const saving = screen.getByText("pages.composer.draftSaving");
    expect(saving).toBeVisible();
    expect(saving).not.toHaveAttribute("role", "status");
    expect(
      screen.queryByText("pages.composer.unsavedChanges"),
    ).not.toBeInTheDocument();

    await user.type(brief, " with newer edits");
    expect(screen.getByText("pages.composer.unsavedChanges")).toBeVisible();
    expect(
      screen.queryByText("pages.composer.draftSaving"),
    ).not.toBeInTheDocument();

    await act(async () => {
      firstWrite.resolve(true);
      await firstWrite.promise;
    });

    await waitFor(() =>
      expect(saveComposerDraftChangesMock).toHaveBeenCalledTimes(2),
    );
    expect(screen.getByText("pages.composer.draftSaving")).toBeVisible();

    await act(async () => {
      latestWrite.resolve(true);
      await latestWrite.promise;
    });

    expect(await screen.findByText("pages.composer.draftSaved")).toBeVisible();
    expect(
      screen.queryByText("pages.composer.draftSaving"),
    ).not.toBeInTheDocument();
  });

  it("preserves the last saved revision during a failed write and restores the next successful revision in a fresh owner", async () => {
    const { bytes, open: openRepository, put } = createDraftStorage();
    const scope = { tenantId: "tenant-a", userId: "reviewer-a" };
    const savedDraft = savedNaturalLanguageDraft();
    const writer = openRepository();
    await expect(writer.save(scope, savedDraft)).resolves.toBe(true);
    const savedBytes = bytes();
    loadComposerDraftMock.mockImplementation(writer.loadResult);
    saveComposerDraftChangesMock.mockImplementation(writer.saveChanges);
    put.mockRejectedValueOnce(new DOMException("Failed to put", "AbortError"));

    const user = userEvent.setup();
    const { unmount } = renderLaunchRunPage();
    const brief = screen.getByTestId("composer-nl-brief");
    await waitFor(() => expect(brief).toHaveValue("Previously saved request"));
    await user.clear(brief);
    await user.type(brief, "Updated policy request");

    expect(
      await screen.findByText("pages.composer.draftSaveFailed"),
    ).toHaveAttribute("role", "status");
    expect(screen.getByText("pages.composer.unsavedChanges")).toBeVisible();
    expect(brief).toHaveValue("Updated policy request");
    expect(useComposerDraftStore.getState().drafts[savedDraft.key]).toEqual(
      savedDraft,
    );
    expect(bytes()).toBe(savedBytes);
    await expect(openRepository().load(scope, savedDraft.key)).resolves.toEqual(
      savedDraft,
    );

    const dataSnapshot = screen.getByTestId("composer-nl-data-snapshot");
    await user.type(dataSnapshot, VALID_ARTIFACT_ID);
    expect(await screen.findByText("pages.composer.draftSaved")).toBeVisible();
    expect(
      screen.queryByText("pages.composer.draftSaveFailed"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("pages.composer.unsavedChanges"),
    ).not.toBeInTheDocument();

    const reader = openRepository();
    const recovered = await reader.load(scope, savedDraft.key);
    expect(recovered?.updatedAt).toBeGreaterThan(savedDraft.updatedAt);
    expect(recovered?.values).toEqual({
      ...savedDraft.values,
      nlRequest: "Updated policy request",
      nlDataSourceRef: VALID_ARTIFACT_ID,
    });
    unmount();
    useComposerDraftStore.getState().reset();
    loadComposerDraftMock.mockImplementation(reader.loadResult);
    renderLaunchRunPage();
    await waitFor(() =>
      expect(screen.getByTestId("composer-nl-brief")).toHaveValue(
        "Updated policy request",
      ),
    );
    expect(screen.getByTestId("composer-nl-data-snapshot")).toHaveValue(
      VALID_ARTIFACT_ID,
    );
    expect(put).toHaveBeenCalledTimes(3);
    expect(useComposerDraftStore.getState().drafts[savedDraft.key]).toEqual(
      recovered,
    );
  });

  it("rebases newer edits over the committed version without acknowledging them early", async () => {
    const firstSave = deferred<ComposerDraftSaveResult>();
    const latestSave = deferred<ComposerDraftSaveResult>();
    saveComposerDraftChangesMock
      .mockReturnValueOnce(firstSave.promise)
      .mockReturnValueOnce(latestSave.promise);
    const user = userEvent.setup();
    renderLaunchRunPage();
    const brief = screen.getByTestId("composer-nl-brief");

    await user.type(brief, "First draft");
    await waitFor(() =>
      expect(saveComposerDraftChangesMock).toHaveBeenCalledTimes(1),
    );
    const submitted = saveComposerDraftChangesMock.mock
      .calls[0]![2] as ComposerDraftRecord;
    const current = {
      status: "found",
      draft: {
        ...submitted,
        values: { ...submitted.values, domainHint: "energy" },
      },
    } as const;
    await user.type(brief, " with more edits");
    await act(async () => {
      firstSave.resolve({ status: "saved", current });
      await firstSave.promise;
    });

    expect(screen.getByText("pages.composer.unsavedChanges")).toBeVisible();
    expect(
      screen.queryByText("pages.composer.draftSaved"),
    ).not.toBeInTheDocument();
    expect(useComposerDraftStore.getState().drafts["nl:new"]?.values).toEqual(
      expect.objectContaining({
        nlRequest: "First draft",
        domainHint: "energy",
      }),
    );
    expect(brief).toHaveValue("First draft with more edits");
    expect(screen.getByLabelText("pages.composer.domainHint")).toHaveValue(
      "energy",
    );
    await waitFor(() =>
      expect(saveComposerDraftChangesMock).toHaveBeenCalledTimes(2),
    );
    expect(saveComposerDraftChangesMock.mock.calls[1]![1]).toBe(current);
    const rebased = saveComposerDraftChangesMock.mock
      .calls[1]![2] as ComposerDraftRecord;
    expect(rebased.values).toMatchObject({
      nlRequest: "First draft with more edits",
      domainHint: "energy",
    });
    await act(async () => {
      latestSave.resolve({
        status: "saved",
        current: { status: "found", draft: rebased },
      });
      await latestSave.promise;
    });
    expect(screen.getByText("pages.composer.draftSaved")).toBeVisible();
    expect(useComposerDraftStore.getState().drafts["nl:new"]?.values).toEqual(
      expect.objectContaining({ nlRequest: "First draft with more edits" }),
    );
  });

  it("rechecks explicit field choices and carries independent changes into a fresh read", async () => {
    const { bytes, open, put } = createDraftStorage();
    const original = savedNaturalLanguageDraft();
    const scope = { tenantId: "tenant-a", userId: "reviewer-a" };
    const browserTab = open();
    const otherTab = open();
    await otherTab.save(scope, original);
    loadComposerDraftMock.mockImplementation(browserTab.loadResult);
    saveComposerDraftChangesMock.mockImplementation(browserTab.saveChanges);
    const user = userEvent.setup();
    renderLaunchRunPage();

    const brief = await screen.findByDisplayValue("Previously saved request");
    const firstBaseline = await otherTab.loadResult(scope, original.key);
    const first = await otherTab.saveChanges(
      scope,
      firstBaseline,
      {
        ...original,
        values: { ...original.values, nlRequest: "Other tab brief" },
      },
      original.values,
    );
    if (first.status !== "saved") {
      throw new Error("Other tab did not save");
    }
    const firstBytes = bytes();

    await user.clear(brief);
    await user.type(brief, "My brief");
    const snapshot = screen.getByTestId("composer-nl-data-snapshot");
    await user.type(snapshot, VALID_ARTIFACT_ID);
    const field = await screen.findByTestId(
      "composer-draft-conflict-field-nlRequest",
    );
    const apply = screen.getByRole("button", {
      name: "pages.composer.draftConflictApply",
    });
    const keepMine = () =>
      screen.getByRole("radio", { name: /pages.composer.draftConflictLocal/ });
    const useSaved = () =>
      screen.getByRole("radio", { name: /pages.composer.draftConflictStored/ });
    expect(within(field).getByText("Other tab brief")).toBeVisible();
    expect(within(field).getByText("My brief")).toBeVisible();
    expect(
      screen.getByRole("heading", {
        name: "pages.composer.draftConflictTitle",
      }),
    ).toHaveFocus();
    expect(screen.getByTestId("composer-nl-form")).toHaveAttribute("inert");
    expect(
      screen.queryByText("pages.composer.draftSaving"),
    ).not.toBeInTheDocument();
    expect(apply).toBeDisabled();
    expect(bytes()).toBe(firstBytes);
    expect(put).toHaveBeenCalledTimes(2);
    await user.click(keepMine());
    expect(apply).toBeEnabled();

    await otherTab.saveChanges(
      scope,
      first.current,
      {
        ...original,
        values: { ...original.values, nlRequest: "Other tab advanced" },
      },
      original.values,
    );
    const advancedBytes = bytes();
    await user.click(apply);
    expect(await within(field).findByText("Other tab advanced")).toBeVisible();
    expect(apply).toBeDisabled();
    expect(bytes()).toBe(advancedBytes);
    expect(put).toHaveBeenCalledTimes(3);

    put.mockRejectedValueOnce(new DOMException("Aborted", "AbortError"));
    await user.click(useSaved());
    await user.click(apply);
    expect(
      await screen.findByText("pages.composer.draftConflictSaveFailed"),
    ).toHaveAttribute("role", "status");
    expect(useSaved()).toBeChecked();
    expect(bytes()).toBe(advancedBytes);
    await user.click(apply);
    await waitFor(() =>
      expect(
        screen.queryByTestId("composer-draft-conflict"),
      ).not.toBeInTheDocument(),
    );
    expect(brief).toHaveValue("Other tab advanced");
    expect(snapshot).toHaveValue(VALID_ARTIFACT_ID);
    expect(screen.getByTestId("composer-nl-form")).not.toHaveAttribute("inert");
    await expect(open().load(scope, original.key)).resolves.toMatchObject({
      values: {
        nlRequest: "Other tab advanced",
        nlDataSourceRef: VALID_ARTIFACT_ID,
      },
    });
    expect(put).toHaveBeenCalledTimes(5);
  });

  it("does not recreate a removed draft when the operator discards local edits", async () => {
    const { bytes, open, put } = createDraftStorage();
    const draft = savedNaturalLanguageDraft();
    const scope = { tenantId: "tenant-a", userId: "reviewer-a" };
    const browserTab = open();
    const otherTab = open();
    await otherTab.save(scope, draft);
    loadComposerDraftMock.mockImplementation(browserTab.loadResult);
    saveComposerDraftChangesMock.mockImplementation(browserTab.saveChanges);
    const user = userEvent.setup();
    renderLaunchRunPage();

    const brief = await screen.findByDisplayValue("Previously saved request");
    await otherTab.delete(scope, draft.key);
    await user.clear(brief);
    await user.type(brief, "Retained only in this tab");
    expect(
      await screen.findByText("pages.composer.draftRemovedTitle"),
    ).toBeVisible();
    expect(brief).toHaveValue("Retained only in this tab");
    expect(bytes()).toBe("[]");

    await user.click(
      screen.getByRole("button", { name: "pages.composer.draftDiscardLocal" }),
    );
    await waitFor(() =>
      expect(
        screen.queryByTestId("composer-draft-conflict"),
      ).not.toBeInTheDocument(),
    );
    expect(brief).toHaveValue("");
    expect(deleteComposerDraftMock).not.toHaveBeenCalled();
    await expect(open().load(scope, draft.key)).resolves.toBeNull();
    expect(put).toHaveBeenCalledTimes(1);
  });

  it("drops a late conflict from the previous verified session of the same account", async () => {
    const pending = deferred<ComposerDraftSaveResult>();
    const oldDraft = savedNaturalLanguageDraft("Previous session");
    const newDraft = savedNaturalLanguageDraft("Current session");
    const userIdentity = { tenant_id: "tenant-a", user_id: "reviewer-a" };
    useAuthzMock.mockReturnValue({
      status: "ready",
      user: userIdentity,
      sessionGeneration: 1,
    });
    loadComposerDraftMock
      .mockResolvedValueOnce(oldDraft)
      .mockResolvedValue(newDraft);
    saveComposerDraftChangesMock.mockReturnValueOnce(pending.promise);
    const user = userEvent.setup();
    renderLaunchRunPage("/compose", <ComposerIdentityRerenderHarness />);

    const brief = await screen.findByDisplayValue("Previous session");
    await user.type(brief, " edit");
    await waitFor(() =>
      expect(saveComposerDraftChangesMock).toHaveBeenCalled(),
    );
    useAuthzMock.mockReturnValue({
      status: "ready",
      user: userIdentity,
      sessionGeneration: 2,
    });
    await user.click(screen.getByRole("button", { name: "Refresh identity" }));
    await waitFor(() => expect(brief).toHaveValue("Current session"));
    expect(
      screen.queryByText("pages.composer.draftSaving"),
    ).not.toBeInTheDocument();

    await act(async () => {
      pending.resolve({
        status: "conflict",
        reason: "fields",
        current: { status: "found", draft: oldDraft },
        conflicts: [
          {
            path: ["nlRequest"],
            local: "Old edit",
            stored: "Previous session",
          },
        ],
        values: oldDraft.values,
      });
      await pending.promise;
    });
    expect(
      screen.queryByTestId("composer-draft-conflict"),
    ).not.toBeInTheDocument();
    expect(useComposerDraftStore.getState().drafts[oldDraft.key]).toEqual(
      newDraft,
    );
    expect(brief).toHaveValue("Current session");
  });

  it("does not restore tenant A when its save completes after switching to tenant B", async () => {
    const tenantASave = deferred<boolean>();
    const tenantBLoad = deferred<unknown>();
    saveComposerDraftMock.mockReturnValue(tenantASave.promise);
    loadComposerDraftMock.mockImplementation(
      (draftScope: { userId: string }) =>
        draftScope.userId === "reviewer-a"
          ? Promise.resolve(null)
          : tenantBLoad.promise,
    );
    const user = userEvent.setup();
    renderLaunchRunPage("/compose", <ComposerIdentityRerenderHarness />);
    await user.type(screen.getByTestId("composer-nl-brief"), "Tenant A draft");
    await waitFor(() => expect(saveComposerDraftMock).toHaveBeenCalled());
    useAuthzMock.mockReturnValue({
      status: "ready",
      user: { tenant_id: "tenant-b", user_id: "reviewer-b" },
    });

    await user.click(screen.getByRole("button", { name: "Refresh identity" }));
    await waitFor(() => {
      expect(loadComposerDraftMock).toHaveBeenCalledWith(
        { tenantId: "tenant-b", userId: "reviewer-b" },
        "nl:new",
      );
    });
    await act(async () => {
      tenantASave.resolve(true);
      await Promise.resolve();
    });

    expect(useComposerDraftStore.getState().drafts).toEqual({});
    expect(
      screen.queryByText("pages.composer.restoredDraftTitle"),
    ).not.toBeInTheDocument();
  });

  it("allows a new save after reset invalidates a pending hydration", async () => {
    const load = deferred<unknown>();
    loadComposerDraftMock.mockReturnValueOnce(load.promise);
    const user = userEvent.setup();
    renderLaunchRunPage();

    await user.click(
      screen.getByRole("button", { name: "pages.composer.reset" }),
    );
    await user.type(screen.getByTestId("composer-nl-brief"), "New draft");
    await waitFor(() => expect(saveComposerDraftMock).toHaveBeenCalled());
    await waitFor(() => {
      expect(
        useComposerDraftStore.getState().drafts["nl:new"]?.values,
      ).toMatchObject({ nlRequest: "New draft" });
    });

    await act(async () => {
      load.resolve({
        fromRunId: null,
        key: "nl:new",
        mode: "nl",
        updatedAt: 1_710_000_000_000,
        values: { nlRequest: "Prior draft" },
      });
      await Promise.resolve();
    });
    expect(
      useComposerDraftStore.getState().drafts["nl:new"]?.values,
    ).toMatchObject({
      nlRequest: "New draft",
    });
  });

  it("does not project execution policy as capability discovery chrome", () => {
    loadComposerDraftMock.mockReturnValue(new Promise(() => undefined));
    const capabilities = (enabled: boolean) => ({
      data: {
        constraints: {
          max_nl_iterations: 4,
          max_parallel_models: 3,
        },
        fallback_rules: {
          execution_policy: {
            auto_materialization: enabled,
            multimodel_nl: enabled,
            producer_ref: "runtime/http/services/_control_contracts.py",
            required_preflight: enabled,
          },
        },
        features: [],
      },
    });
    useCapabilitiesMock.mockReturnValue(capabilities(true));
    renderLaunchRunPage();

    expect(
      screen.queryByTestId("composer-capability-tiles"),
    ).not.toBeInTheDocument();
  });

  it("reads a prior provider-quality ledger as advisory evidence without choosing a profile", async () => {
    const runId = "R_prior-quality";
    const ledgerRef = {
      artifact_id: `sha256:${"a".repeat(64)}`,
      kind: "runtime.provider_model_quality_ledger",
      manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
      media_type: "application/json",
    };
    useRunDetailsMock.mockReturnValue({
      data: {
        run: {
          finished_at: "2026-12-24T10:00:00Z",
          root_artifacts: [ledgerRef],
          run_id: runId,
          source_kind: "core_run",
          status: "completed",
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useArtifactContentMock.mockReturnValue({
      data: {
        artifact: {
          artifact_id: ledgerRef.artifact_id,
          kind: ledgerRef.kind,
          manifest_profile_sha256: ledgerRef.manifest_profile_sha256,
          max_bytes: 32 * 1024,
          media_type: "application/json",
          mode: "json",
          preview: {
            entries: [
              {
                evidence_key: "openai:gpt-5.4",
                model_fingerprint: "sha256:model",
                model_id: "openai/gpt-5.4",
                metrics: {
                  latency_ms_avg: 125,
                  sample_count: 3,
                  selected_variant_quality_avg: 0.8,
                },
                provider: "openai",
              },
            ],
            schema_version: "policyos.provider_model_quality_ledger.v1",
          },
          size_bytes: 2048,
          truncated: false,
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    const user = userEvent.setup();
    renderLaunchRunPage(`/compose?mode=nl&fromRun=${runId}`);

    const advisory = await screen.findByTestId(
      "composer-historical-quality-advisory",
    );
    expect(advisory).toHaveAttribute("data-status", "not_established");
    expect(advisory).toHaveTextContent(
      "pages.composer.historicalQualitySelectProfile",
    );
    expect(screen.getByTestId("llm-profile-openai_primary")).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(screen.getByTestId("llm-profile-gonka_alternative")).toHaveAttribute(
      "aria-pressed",
      "false",
    );

    await user.click(screen.getByTestId("llm-profile-openai_primary"));
    expect(
      await screen.findByTestId("historical-quality-rows"),
    ).toHaveTextContent("openai / openai/gpt-5.4");
    expect(advisory).toHaveTextContent(
      "pages.composer.historicalQualitySamples",
    );
    expect(advisory).toHaveTextContent("Samples: 3");
    expect(advisory).toHaveTextContent("pages.composer.historicalQualityLimit");
    expect(screen.getByTestId("llm-profile-openai_primary")).toHaveAttribute(
      "aria-pressed",
      "true",
    );

    await user.click(screen.getByTestId("llm-profile-gonka_alternative"));
    expect(screen.getByTestId("llm-profile-gonka_alternative")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByTestId("llm-profile-openai_primary")).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(advisory).toHaveTextContent(
      "pages.composer.historicalQualityNoMatchingModel",
    );
  });

  it("keeps the advisory not established when the prior ledger is absent or unreadable", async () => {
    const runId = "R_prior-no-ledger";
    useRunDetailsMock.mockReturnValue({
      data: {
        run: {
          finished_at: "2026-12-24T10:00:00Z",
          root_artifacts: [],
          run_id: runId,
          source_kind: "core_run",
          status: "completed",
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    const user = userEvent.setup();
    renderLaunchRunPage(`/compose?mode=nl&fromRun=${runId}`);

    const advisory = await screen.findByTestId(
      "composer-historical-quality-advisory",
    );
    expect(advisory).toHaveAttribute("data-status", "not_established");
    expect(advisory).toHaveTextContent(
      "pages.composer.historicalQualityNoLedger",
    );
    expect(useArtifactContentMock).toHaveBeenCalledWith(undefined, {
      enabled: false,
      maxBytes: 32 * 1024,
    });

    await user.click(screen.getByTestId("llm-profile-openai_primary"));
    expect(screen.getByTestId("llm-profile-openai_primary")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByTestId("llm-profile-gonka_alternative")).toHaveAttribute(
      "aria-pressed",
      "false",
    );
  });

  it("does not read a persisted ledger from a source run that is not completed", async () => {
    const runId = "R_prior-nonterminal";
    const ledgerRef = {
      artifact_id: `sha256:${"c".repeat(64)}`,
      kind: "runtime.provider_model_quality_ledger",
      manifest_profile_sha256: `sha256:${"d".repeat(64)}`,
      media_type: "application/json",
    };
    useRunDetailsMock.mockReturnValue({
      data: {
        run: {
          finished_at: null,
          root_artifacts: [ledgerRef],
          run_id: runId,
          source_kind: "core_run",
          status: "running",
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    renderLaunchRunPage(`/compose?mode=nl&fromRun=${runId}`);

    const advisory = await screen.findByTestId(
      "composer-historical-quality-advisory",
    );
    expect(advisory).toHaveAttribute("data-status", "not_established");
    expect(advisory).toHaveTextContent(
      "pages.composer.historicalQualityUnavailable",
    );
    expect(useArtifactContentMock).toHaveBeenCalledWith(undefined, {
      enabled: false,
      maxBytes: 32 * 1024,
    });
  });

  it("does not raise readiness from local model-count scoring", () => {
    useLlmProfilesMock.mockReturnValue({
      data: {
        profiles: Array.from({ length: 12 }, (_, index) => ({
          description: `Model ${index}`,
          display_name: `Model ${index}`,
          input_cost_per_mtoken_usd: 0.4,
          model_id: `provider/model-${index}`,
          output_cost_per_mtoken_usd: 1.2,
          profile_id: `profile_${index}`,
          provider: "Provider",
        })),
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    renderLaunchRunPage();

    expect(
      screen.queryByTestId("composer-readiness-score"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("pages.composer.readinessTitle"),
    ).not.toBeInTheDocument();
  });

  it("hydrates and discards a saved workflow draft for replans", async () => {
    loadComposerDraftMock.mockImplementation(
      async (_scope: unknown, key: string) => {
        if (key === "workflow:run-42") {
          return {
            fromRunId: "run-42",
            key,
            mode: "workflow",
            updatedAt: Date.now(),
            values: {
              checkpointPolicy: "strict",
              customParams: [],
              dataSourceRef: "sha256:draft-snapshot",
              dataSourceProfileSha256: "",
              dataSourceType: "snapshot",
              executionIntent: "Saved operator intent",
              expectedOutputs: [
                { description: "Decision packet", kind: "decision_packet" },
              ],
              governanceConstraints: [
                {
                  rule: "Block illegal outcomes",
                  scope: "legal",
                  severity: "blocker",
                },
              ],
              modelSpecRef: "",
              policySpecRef: "",
              trinityRef: "",
            },
          };
        }
        return null;
      },
    );

    const user = userEvent.setup();
    renderLaunchRunPage("/compose?fromRun=run-42");

    expect(
      await screen.findByDisplayValue("Saved operator intent"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.composer.restoredDraftTitle"),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "pages.composer.discardDraft" }),
    );

    expect(deleteComposerDraftMock).toHaveBeenCalledWith(
      { tenantId: "tenant-a", userId: "reviewer-a" },
      "workflow:run-42",
    );
  });

  async function restoreMultipleRecipients(
    enabled: boolean,
    caps: ReturnType<typeof useCapabilitiesMock>,
    profiles: ReturnType<typeof useLlmProfilesMock>,
  ) {
    caps.data.fallback_rules.execution_policy.multimodel_nl = enabled;
    const [primary, second] = profiles.data.profiles;
    useLlmProfilesMock.mockReturnValue({
      ...profiles,
      data: { profiles: [primary, { ...second, model_id: "model-b" }] },
    });
    const saved = savedNaturalLanguageDraft();
    loadComposerDraftMock.mockResolvedValue({
      ...saved,
      values: {
        ...saved.values,
        selectedLlmModels: ["gonka_alternative", "openai_primary"],
        nlDataSourceRef: "sha256:data-snapshot",
      },
    });
    const user = userEvent.setup();
    renderLaunchRunPage();
    expect(
      await screen.findByText("pages.composer.comparisonNeedsConfirmation"),
    ).toBeInTheDocument();
    const launch = screen.getByTestId("composer-launch-nl");
    expect(launch).toBeDisabled();
    return { user, launch };
  }
  it("requires fresh confirmation for a restored comparison", async () => {
    const { user, launch } = await restoreMultipleRecipients(
      true,
      useCapabilitiesMock(),
      useLlmProfilesMock(),
    );
    const compare = screen.getByTestId("composer-compare-profiles");
    expect(compare).not.toBeChecked();
    await user.click(compare);
    await waitFor(() => expect(launch).toBeEnabled());
    expect(useLaunchNlRunMock().mutate).not.toHaveBeenCalled();
  });
  it("requires a single recipient when comparison is disabled", async () => {
    const { user, launch } = await restoreMultipleRecipients(
      false,
      useCapabilitiesMock(),
      useLlmProfilesMock(),
    );
    expect(
      screen.queryByTestId("composer-compare-profiles"),
    ).not.toBeInTheDocument();
    await user.click(screen.getByTestId("llm-profile-openai_primary"));
    await waitFor(() => expect(launch).toBeEnabled());
    expect(useLaunchNlRunMock().mutate).not.toHaveBeenCalled();
  });

  it("keeps all explicit recipients in order and requires separate comparison opt-in", async () => {
    const mutate = vi.fn();
    useLaunchNlRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate,
      recovery: { data: null, error: null },
    });
    const current = useLlmProfilesMock();
    const [primary, alternate] = current.data.profiles;
    const second = {
      ...alternate,
      profile_id: "local_b",
      model_id: "distinct-b",
      display_name: "Model B",
    };
    useLlmProfilesMock.mockReturnValue({
      ...current,
      data: { profiles: [primary, alternate, second] },
    });
    const user = userEvent.setup();
    renderLaunchRunPage();
    await user.type(
      screen.getByTestId("composer-nl-brief"),
      "Compare two candidate analyses.",
    );
    await user.type(
      screen.getByTestId("composer-nl-data-snapshot"),
      "sha256:data-snapshot",
    );
    const optIn = screen.getByTestId("composer-compare-profiles");
    const launch = screen.getByTestId("composer-launch-nl");
    expect(optIn).not.toBeChecked();
    await user.click(optIn);
    await user.click(screen.getByTestId("llm-profile-local_b"));
    await user.click(screen.getByTestId("llm-profile-openai_primary"));
    await user.click(screen.getByTestId("llm-profile-gonka_alternative"));
    expect(
      screen.getByText("pages.composer.comparisonInvalid"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("llm-profile-gonka_alternative")).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(mutate).not.toHaveBeenCalled();
    await user.click(optIn);
    expect(launch).toBeDisabled();
    expect(screen.getByTestId("llm-profile-local_b")).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    await user.click(optIn);
    await user.click(screen.getByTestId("llm-profile-local_b"));
    await user.click(screen.getByTestId("llm-profile-openai_primary"));
    await waitFor(() => expect(launch).toBeEnabled());
    await user.click(launch);
    await waitFor(() =>
      expect(mutate).toHaveBeenCalledWith(
        expect.objectContaining({
          llm_model: "distinct-b",
          llm_models: ["distinct-b", "openai/gpt-5.4"],
          llm_profile_ids: ["local_b", "openai_primary"],
        }),
        expect.any(Object),
      ),
    );
    expect(mutate).toHaveBeenCalledTimes(1);
  });

  it("persists NL drafts, builds a launch request, and navigates to the created run", async () => {
    const mutateMock = vi.fn(
      (
        payload: Record<string, unknown>,
        options?: {
          onSuccess?: (data: { run_id: string; status: string }) => void;
        },
      ) => {
        options?.onSuccess?.({
          run_id: "run-created",
          status: "accepted",
        });
      },
    );
    useLaunchNlRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate: mutateMock,
      recovery: { data: null, error: null },
    });

    const user = userEvent.setup();
    renderLaunchRunPage();

    await user.type(
      screen.getByTestId("composer-nl-brief"),
      "Assess inflation risks and list blockers first.",
    );
    await user.type(
      screen.getByTestId("composer-nl-data-snapshot"),
      "sha256:data-snapshot",
    );
    await user.type(
      screen.getByPlaceholderText("pages.composer.profileIdPlaceholder"),
      "openai/gpt-5.4",
    );
    await user.click(
      screen.getByRole("button", { name: "pages.composer.selectProfile" }),
    );
    expect(
      screen.getByText("pages.composer.profileSelectionUnavailable"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("composer-launch-nl")).toBeDisabled();
    await user.click(screen.getByTestId("llm-profile-gonka_alternative"));
    expect(
      screen.getByTestId("llm-profile-gonka_alternative"),
    ).toHaveTextContent("https://proxy.gonka.test/v1");
    expect(
      screen.getByTestId("llm-profile-gonka_alternative"),
    ).toHaveTextContent("pages.composer.modelOutputCandidate");
    expect(
      screen.getByTestId("llm-profile-gonka_alternative"),
    ).toHaveTextContent("pages.composer.inputCostUnknown");

    await waitFor(() => expect(saveComposerDraftMock).toHaveBeenCalled(), {
      timeout: 2_000,
    });

    const launchButton = screen.getByTestId("composer-launch-nl");
    await waitFor(() => expect(launchButton).toBeEnabled());
    await user.click(launchButton);

    expect(mutateMock).toHaveBeenCalledWith(
      expect.objectContaining({
        checkpoint_policy: "strict",
        data_source: {
          data_snapshot_ref: "sha256:data-snapshot",
        },
        llm_model: "openai/gpt-5.4",
        llm_models: ["openai/gpt-5.4"],
        llm_profile_ids: ["gonka_alternative"],
        max_parallel_models: 1,
        request: "Assess inflation risks and list blockers first.",
      }),
      expect.any(Object),
    );

    expect(await screen.findByText("Run detail page")).toBeInTheDocument();
    expect(deleteComposerDraftMock).toHaveBeenCalledWith(
      { tenantId: "tenant-a", userId: "reviewer-a" },
      "nl:new",
    );
  }, 15_000);

  it("restores an exact server framing pointer and binds it only after fresh Composer confirmation", async () => {
    const framedDraft = savedFramedNaturalLanguageDraft();
    loadComposerDraftMock.mockResolvedValue(framedDraft);
    const serverReadback = restoredProblemFramingReadback();
    const get = vi
      .spyOn(runtimeApiClient, "GET")
      .mockImplementation(async (path) => {
        if (path !== "/api/v1/control/runs/nl/framing/{revision_id}") {
          throw new Error(`Unexpected framing GET: ${path}`);
        }
        return {
          data: serverReadback,
          error: undefined,
          response: new Response(JSON.stringify(serverReadback), {
            headers: { "Content-Type": "application/json" },
            status: 200,
          }),
        } as never;
      });
    const mutate = vi.fn();
    useLaunchNlRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate,
      recovery: { data: null, error: null },
    });
    const user = userEvent.setup();
    renderLaunchRunPage();

    expect(
      await screen.findByText("Increase the reach of income support."),
    ).toBeVisible();
    expect(get).toHaveBeenCalledWith(
      "/api/v1/control/runs/nl/framing/{revision_id}",
      expect.objectContaining({
        cache: "no-store",
        params: {
          path: { revision_id: FRAMING_POINTER.revisionRef.artifact_id },
          query: {
            manifest_profile_sha256:
              FRAMING_POINTER.revisionRef.manifest_profile_sha256,
          },
        },
      }),
    );

    const confirm = screen.getByRole("button", {
      name: "clerk.framing.confirmFrame",
    });
    expect(
      screen.queryByRole("button", { name: "clerk.framing.launch" }),
    ).not.toBeInTheDocument();
    confirm.focus();
    await user.keyboard("{Enter}");
    const launchWithFraming = await screen.findByRole("button", {
      name: "clerk.framing.launch",
    });
    await user.click(launchWithFraming);

    expect(mutate).toHaveBeenCalledWith(
      expect.objectContaining({
        context: expect.objectContaining({
          policy_problem_framing: {
            frame_id: FRAMING_POINTER.frameId,
            frame_scope_ref: FRAMING_POINTER.frameScopeRef,
            revision_ref: FRAMING_POINTER.revisionRef,
          },
        }),
        request: "Restore the income support policy.",
      }),
      expect.any(Object),
    );
    get.mockRestore();
  }, 15_000);

  it("drops the saved frame binding when the Composer question changes", async () => {
    loadComposerDraftMock.mockResolvedValue(savedFramedNaturalLanguageDraft());
    const serverReadback = restoredProblemFramingReadback();
    const get = vi
      .spyOn(runtimeApiClient, "GET")
      .mockImplementation(async (path) => {
        if (path !== "/api/v1/control/runs/nl/framing/{revision_id}") {
          throw new Error(`Unexpected framing GET: ${path}`);
        }
        return {
          data: serverReadback,
          error: undefined,
          response: new Response(JSON.stringify(serverReadback), {
            headers: { "Content-Type": "application/json" },
            status: 200,
          }),
        } as never;
      });
    const mutate = vi.fn();
    useLaunchNlRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate,
      recovery: { data: null, error: null },
    });
    const user = userEvent.setup();
    renderLaunchRunPage();

    const confirm = await screen.findByRole("button", {
      name: "clerk.framing.confirmFrame",
    });
    await user.click(confirm);
    expect(
      await screen.findByRole("button", { name: "clerk.framing.launch" }),
    ).toBeEnabled();

    const brief = screen.getByTestId("composer-nl-brief");
    await user.clear(brief);
    await user.type(brief, "Assess a different policy question.");
    await waitFor(() => {
      expect(saveComposerDraftMock).toHaveBeenCalledWith(
        { tenantId: "tenant-a", userId: "reviewer-a" },
        expect.objectContaining({ problemFramingSelection: null }),
      );
    });
    expect(
      screen.queryByRole("button", { name: "clerk.framing.launch" }),
    ).not.toBeInTheDocument();

    await user.click(screen.getByTestId("composer-launch-nl"));
    const body = mutate.mock.calls[0]?.[0] as Record<string, unknown>;
    expect(body.request).toBe("Assess a different policy question.");
    expect(body).not.toHaveProperty("context.policy_problem_framing");
    get.mockRestore();
  }, 15_000);

  function mockRecoveredProgram(
    progress: Record<string, unknown> = {},
    retry = false,
  ) {
    const recoveryPermissions = new Set(["runs.launch", "runs.view"]);
    const canRecover = (permission: string) =>
      recoveryPermissions.has(permission);
    useMaybeAuthzMock.mockReturnValue({
      can: canRecover,
      decision: {
        can: canRecover,
        isWorkspaceAllowed: (workspaceKey: string) =>
          workspaceKey === "scenarioComposer" && canRecover("runs.launch"),
        kind: "verified",
      },
      errorKind: null,
      sessionGeneration: readAuthSessionGeneration(),
      status: "ready",
      user: { tenant_id: "tenant-a", cell_id: "cell-a", user_id: "reviewer-a" },
    });
    const mutate = vi.fn();
    useLaunchNlRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate,
      recovery: {
        error: null,
        data: {
          record: {
            idempotencyKey: retry ? "still-unresolved" : null,
            runId: "run-A",
            status: "admitted",
            producerEventIds: [],
          },
          [retry ? "retryParent" : "attempt"]: {
            effective_execution_profile: "dev",
            attempt_id: "a".repeat(32),
            status: "admitted",
            run_id: "run-A",
            job_id: "job-A",
            owner_binding: {
              tenant_id: "tenant-a",
              cell_id: "cell-a",
              run_id: "run-A",
            },
            producer_event_ids: [],
          },
        },
      },
    });
    const runDetails = {
      meta: {
        generated_at: "2026-11-29T10:00:00Z",
        request_id: "request-run-A",
        source_kinds: ["core_run"],
      },
      run: {
        run_id: "core-A",
        source_kind: "core_run",
        status: "running",
        tenant_id: "tenant-a",
        cell_id: "cell-a",
        control_job_id: "job-A",
      },
    };
    const completedJob = {
      job_id: "job-A",
      run_id: "run-A",
      kind: "natural_language_run",
      state: "completed",
      effective_execution_profile: "dev",
      progress: { core_run_id: "core-A", ...progress },
    };
    const get = vi
      .spyOn(runtimeApiClient, "GET")
      .mockImplementation(async (path) => {
        const data =
          path === "/api/v1/control/jobs/{job_id}"
            ? completedJob
            : path === "/api/v1/runs/{run_id}"
              ? runDetails
              : null;
        if (data === null) {
          throw new Error(`Unexpected recovery GET: ${path}`);
        }
        return {
          data,
          error: undefined,
          response: new Response(JSON.stringify(data), {
            headers: { "Content-Type": "application/json" },
            status: 200,
          }),
        } as never;
      });
    const post = vi.spyOn(runtimeApiClient, "POST");
    return { mutate, get, post };
  }

  it.each([false, true])(
    "submits only the explicitly selected whole program and preserves the ordinary form request (retry %s)",
    async (retry) => {
      const review = {
        artifact_id: "sha256:" + "b".repeat(64),
        kind: "runtime.quality.program_composition_review",
        media_type: "application/json",
        manifest_profile_sha256: "sha256:" + "d".repeat(64),
      };
      const options = [
        ["repair", "cash"],
        ["cash", "relocation"],
      ];
      const { mutate, get, post } = mockRecoveredProgram(
        {
          stage: "program_composition_review",
          job_id: "job-A",
          run_id: "run-A",
          core_run_attempt: 1,
          execution_intent_band: "candidate_only",
          state: "completed",
          execution_band: "candidate",
          candidate_computation_status: "not_established",
          producer_cost_projection_status: "reconciled",
          cost_events: [],
          program_review_status: "candidate_relation",
          program_review_authority_purpose: "candidate_review_only",
          program_review_ref: review,
          program_review_relation: "one_of_bundles",
          program_review_options: options,
          program_review_option_count: 2,
          program_review_option_spans: [
            { start: 0, end: 15 },
            { start: 19, end: 38 },
          ],
          program_review_group_member_ids: ["repair", "cash", "relocation"],
          program_review_unresolved_member_ids: [],
          n4_status: "not_run",
          n5_status: "not_run",
          n8_status: "not_run",
          n9_status: "not_run",
          s8_status: "not_run",
          simulation_status: "not_run",
          publication_status: "not_run",
        },
        retry,
      );
      useAuthzMock.mockReturnValue(useMaybeAuthzMock());
      try {
        const user = userEvent.setup();
        renderLaunchRunPage();
        const pending = "common.admissionRecovery.program.pendingChoice";
        const admitted = "common.admissionRecovery.serverObserved";
        // Wait for the recovery read before searching the whole form by role.
        expect(
          await screen.findByText(retry ? pending : admitted),
        ).toBeVisible();
        const button = await screen.findByRole("button", {
          name: /program.choose.*cash \+ relocation/,
        });
        expect(button).toBeDisabled();
        expect(
          screen.queryByText(retry ? admitted : pending),
        ).not.toBeInTheDocument();
        expect(mutate).not.toHaveBeenCalled();
        const question = "Repair and cash or cash and relocation";
        await user.type(screen.getByTestId("composer-nl-brief"), question);
        await user.click(screen.getByTestId("llm-profile-openai_primary"));
        await waitFor(() => expect(button).toBeEnabled());
        await user.click(button);
        await waitFor(() => expect(mutate).toHaveBeenCalledTimes(1));
        const body = mutate.mock.calls[0][0];
        expect(body.request).toEqual(question);
        expect(body.context.program_review_choice).toEqual({
          parent_job_id: "job-A",
          review_ref: review,
          member_ids: options[1],
        });
        // The choice is one explicit click. A subsequent ordinary draft launch
        // must not silently inherit the planning-only request.
        await user.click(screen.getByTestId("composer-launch-nl"));
        await waitFor(() => expect(mutate).toHaveBeenCalledTimes(2));
        const ordinary = mutate.mock.calls[1][0];
        expect(ordinary.context).not.toHaveProperty("program_review_choice");
        expect(body).toEqual({
          ...ordinary,
          context: {
            ...ordinary.context,
            program_review_choice: body.context.program_review_choice,
          },
        });
      } finally {
        post.mockRestore();
        get.mockRestore();
      }
    },
    15_000,
  );

  it("opens recovered A only on click and keeps the newer working draft B", async () => {
    const savedDraft = { current: null as ComposerDraftRecord | null };
    saveComposerDraftMock.mockImplementation(
      async (_scope: unknown, draft: ComposerDraftRecord) => {
        savedDraft.current = draft;
        return true;
      },
    );
    const { mutate, get, post } = mockRecoveredProgram();
    const user = userEvent.setup();
    renderLaunchRunPage();

    await user.type(screen.getByTestId("composer-nl-brief"), "Working draft B");
    await waitFor(() =>
      expect(savedDraft.current?.values).toMatchObject({
        nlRequest: "Working draft B",
      }),
    );
    expect(screen.queryByText("Run detail page")).not.toBeInTheDocument();
    const link = await screen.findByRole("link", {
      name: "common.admissionRecovery.openRun",
    });
    expect(link).toHaveAttribute("href", "/runs/core-A/overview");
    await user.click(link);

    expect(screen.getByText("Run detail page")).toBeInTheDocument();
    expect(savedDraft.current?.values).toMatchObject({
      nlRequest: "Working draft B",
    });
    expect(deleteComposerDraftMock).not.toHaveBeenCalled();
    expect(mutate).not.toHaveBeenCalled();
    expect(post).not.toHaveBeenCalled();
    expect(get).toHaveBeenCalledWith("/api/v1/control/jobs/{job_id}", {
      cache: "no-store",
      params: { path: { job_id: "job-A" } },
    });
    expect(get).toHaveBeenCalledWith("/api/v1/runs/{run_id}", {
      cache: "no-store",
      params: { path: { run_id: "run-A" }, query: {} },
    });
    post.mockRestore();
    get.mockRestore();
  }, 15_000);

  it("submits a restored legacy NL draft without adding a budget scope", async () => {
    loadComposerDraftMock.mockResolvedValue({
      fromRunId: null,
      key: "nl:new",
      mode: "nl",
      updatedAt: 1_710_000_000_000,
      values: {
        checkpointPolicy: "strict",
        domainHint: "custom",
        executionIntent: "",
        expectedOutputs: [
          { description: "Decision packet", kind: "decision_packet" },
        ],
        governanceConstraints: [
          { rule: "legal review", scope: "legal", severity: "warning" },
        ],
        maxIterations: 3,
        maxParallelModels: 1,
        nlDataSourceRef: "",
        nlRequest: "Restored legacy request",
        perModelBudgetUsd: "",
        runBudgetUsd: "10",
        selectedLlmModels: ["openai_primary"],
      },
    });
    const mutate = vi.fn((_body: Record<string, unknown>) => undefined);
    useLaunchNlRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate,
      recovery: { data: null, error: null },
    });
    const user = userEvent.setup();
    renderLaunchRunPage();
    expect(
      await screen.findByDisplayValue("Restored legacy request"),
    ).toBeInTheDocument();
    const launch = screen.getByTestId("composer-launch-nl");
    await waitFor(() => expect(launch).toBeEnabled());
    await user.click(launch);
    const body = mutate.mock.calls[0]?.[0];
    expect(body?.run_budget_usd).toBe(10);
    expect(Object.hasOwn(body ?? {}, "run_budget_scope")).toBe(false);
    expect(Object.hasOwn(body ?? {}, "candidate_acquisition_intent")).toBe(
      false,
    );
  }, 15_000);

  it.each([
    ["", "pages.composer.runBudgetScope.unspecifiedDescription"],
    ["hard_total_usd", "pages.composer.runBudgetScope.hardDescription"],
    [
      "metered_paid_producers_and_bounded_candidate",
      "pages.composer.runBudgetScope.limitedDescription",
    ],
  ] as const)(
    "submits the selected budget scope %s without changing the cap",
    async (scope, description) => {
      const mutate = vi.fn((_body: Record<string, unknown>) => undefined);
      useLaunchNlRunMock.mockReturnValue({
        error: null,
        isPending: false,
        mutate,
        recovery: { data: null, error: null },
      });
      const user = userEvent.setup();
      renderLaunchRunPage();
      await user.type(
        screen.getByTestId("composer-nl-brief"),
        "Assess affordability.",
      );
      await user.click(screen.getByTestId("llm-profile-openai_primary"));
      await user.type(
        screen.getByLabelText("pages.composer.runBudgetUsd"),
        "12.5",
      );
      await user.selectOptions(
        screen.getByLabelText("pages.composer.runBudgetScope.label"),
        scope,
      );
      expect(screen.getByText(description)).toBeInTheDocument();
      const launch = screen.getByTestId("composer-launch-nl");
      await waitFor(() => expect(launch).toBeEnabled());
      await user.click(launch);
      const body = mutate.mock.calls[0]?.[0];
      expect(body).toBeDefined();
      expect(body?.run_budget_usd).toBe(12.5);
      expect(Object.hasOwn(body ?? {}, "run_budget_scope")).toBe(scope !== "");
      expect(body?.run_budget_scope).toBe(scope || undefined);
      expect(Object.hasOwn(body ?? {}, "candidate_acquisition_intent")).toBe(
        false,
      );
    },
    15_000,
  );

  it("requires an explicit amount for limited scope before submitting", async () => {
    const mutate = vi.fn((_body: Record<string, unknown>) => undefined);
    useLaunchNlRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate,
      recovery: { data: null, error: null },
    });
    const user = userEvent.setup();
    renderLaunchRunPage();
    await user.type(
      screen.getByTestId("composer-nl-brief"),
      "Assess affordability.",
    );
    await user.click(screen.getByTestId("llm-profile-openai_primary"));
    await user.selectOptions(
      screen.getByLabelText("pages.composer.runBudgetScope.label"),
      "metered_paid_producers_and_bounded_candidate",
    );
    const budget = screen.getByLabelText("pages.composer.runBudgetUsd");
    const launch = screen.getByTestId("composer-launch-nl");
    await waitFor(() => expect(launch).toBeDisabled());
    fireEvent.submit(screen.getByTestId("composer-nl-brief"));
    expect(
      screen.getByText("pages.composer.runBudgetScope.limitedBudgetRequired"),
    ).toBeInTheDocument();
    const summary = screen.getByRole("region", {
      name: "pages.composer.invalidFields",
    });
    await user.click(
      within(summary).getByRole("button", {
        name: "pages.composer.runBudgetUsd",
      }),
    );
    expect(budget).toHaveFocus();
    expect(budget).toHaveAccessibleDescription(
      "pages.composer.runBudgetScope.limitedBudgetRequired",
    );
    expect(mutate).not.toHaveBeenCalled();
    await user.type(budget, "5");
    await waitFor(() => expect(launch).toBeEnabled());
    expect(
      screen.queryByRole("region", { name: "pages.composer.invalidFields" }),
    ).not.toBeInTheDocument();
    await user.click(launch);
    expect(mutate.mock.calls[0]?.[0]).toEqual(
      expect.objectContaining({
        run_budget_usd: 5,
        run_budget_scope: "metered_paid_producers_and_bounded_candidate",
      }),
    );
  }, 15_000);

  it("keeps an edited NL draft and validation when the locale changes", async () => {
    const user = userEvent.setup();
    renderLaunchRunPage("/compose", <ComposerLocaleRerenderHarness />);

    const brief = screen.getByTestId("composer-nl-brief");
    const perModelBudget = screen.getByLabelText(
      "pages.composer.perModelBudgetUsd",
    );
    const scope = screen.getByLabelText("pages.composer.runBudgetScope.label");
    await user.type(brief, "Preserve this in-progress policy brief.");
    await user.type(perModelBudget, "17.25");
    await user.selectOptions(
      scope,
      "metered_paid_producers_and_bounded_candidate",
    );

    expect(
      screen.getByText("pages.composer.runBudgetScope.limitedBudgetRequired"),
    ).toBeInTheDocument();
    await user.click(
      screen.getByRole("button", { name: "Switch locale to Ukrainian" }),
    );

    expect(brief).toHaveValue("Preserve this in-progress policy brief.");
    expect(perModelBudget).toHaveValue(17.25);
    expect(scope).toHaveValue("metered_paid_producers_and_bounded_candidate");
    expect(
      screen.getByText("UK: enter the explicit run budget"),
    ).toBeInTheDocument();
  });

  it("launches an ordinary NL run from the exact selected snapshot profile", async () => {
    const mutate = vi.fn((_body: Record<string, unknown>) => undefined);
    useLaunchNlRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate,
      recovery: { data: null, error: null },
    });
    const user = userEvent.setup();
    renderLaunchRunPage();
    await user.type(screen.getByTestId("composer-nl-brief"), "Assess costs.");
    await user.click(screen.getByTestId("llm-profile-openai_primary"));
    const profile = screen.getByTestId("composer-nl-snapshot-profile");
    const snapshot = screen.getByTestId("composer-nl-data-snapshot");
    const launch = screen.getByTestId("composer-launch-nl");
    const profileDigest = `sha256:${"b".repeat(64)}`;
    expect(profile).toBeVisible();
    expect(
      screen.getByTestId("composer-nl-value-profile-id"),
    ).not.toBeVisible();

    fireEvent.change(profile, { target: { value: profileDigest } });
    await waitFor(() => expect(launch).toBeDisabled());
    expect(snapshot).toHaveAttribute("aria-invalid", "true");
    expect(mutate).not.toHaveBeenCalled();
    fireEvent.change(snapshot, { target: { value: VALID_ARTIFACT_ID } });
    fireEvent.change(profile, { target: { value: "sha256:short" } });
    await waitFor(() =>
      expect(profile).toHaveAttribute("aria-invalid", "true"),
    );
    expect(launch).toBeDisabled();
    fireEvent.change(profile, { target: { value: profileDigest } });
    await waitFor(() => expect(launch).toBeEnabled());
    await user.click(launch);

    const request = mutate.mock.calls[0]?.[0];
    expect(request).not.toHaveProperty("joint_interaction_candidate_intent");
    expect(request?.data_source).toEqual({
      data_snapshot_ref: {
        artifact_id: VALID_ARTIFACT_ID,
        kind: "fabric.data_snapshot",
        media_type: "application/json",
        manifest_profile_sha256: profileDigest,
      },
    });
  });

  it("opens collapsed predictive inputs before focusing their missing field", async () => {
    const user = userEvent.setup();
    renderLaunchRunPage();
    await user.type(screen.getByTestId("composer-nl-brief"), "Assess costs.");
    await user.click(screen.getByTestId("llm-profile-openai_primary"));
    const launch = screen.getByTestId("composer-launch-nl");
    await waitFor(() => expect(launch).toBeEnabled());

    const sectionToggle = screen.getByText(
      "pages.composer.predictiveInputs.title",
    );
    await user.click(sectionToggle);
    const unit = screen.getByTestId("composer-nl-value-unit");
    await user.type(unit, "USD");
    await user.click(sectionToggle);
    const profile = screen.getByTestId("composer-nl-value-profile-id");
    expect(profile).not.toBeVisible();
    await waitFor(() => expect(launch).toBeDisabled());

    const summary = await screen.findByRole("region", {
      name: "pages.composer.invalidFields",
    });
    await user.click(
      within(summary).getByRole("button", {
        name: "pages.composer.predictiveInputs.valueProfile",
      }),
    );
    expect(profile).toBeVisible();
    expect(profile).toHaveFocus();
    expect(profile).toHaveAccessibleDescription(
      "pages.composer.predictiveInputs.bundleIncomplete",
    );
    expect(unit).toHaveValue("USD");
  });

  it("requires explicit bounded experiment prerequisites without silently changing scope", async () => {
    const mutate = vi.fn((_body: Record<string, unknown>) => undefined);
    useLaunchNlRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate,
      recovery: { data: null, error: null },
    });
    const user = userEvent.setup();
    renderLaunchRunPage();
    await user.type(
      screen.getByTestId("composer-nl-brief"),
      "Assess affordability.",
    );
    await user.click(screen.getByTestId("llm-profile-openai_primary"));
    const scope = screen.getByLabelText("pages.composer.runBudgetScope.label");
    const budget = screen.getByLabelText("pages.composer.runBudgetUsd");
    const experiment = screen.getByRole("checkbox", {
      name: "pages.composer.candidateExperiment.label",
    });
    const launch = screen.getByTestId("composer-launch-nl");
    expect(experiment).not.toBeChecked();
    expect(experiment).toBeDisabled();
    await user.selectOptions(
      scope,
      "metered_paid_producers_and_bounded_candidate",
    );
    expect(experiment).toBeDisabled();
    await user.type(budget, "5");
    await waitFor(() => expect(experiment).toBeEnabled());
    await user.click(experiment);
    expect(experiment).toBeChecked();
    await user.selectOptions(scope, "hard_total_usd");
    expect(scope).toHaveValue("hard_total_usd");
    expect(experiment).toBeChecked();
    expect(experiment).toHaveAttribute("aria-invalid", "true");
    expect(launch).toBeDisabled();
    expect(mutate).not.toHaveBeenCalled();
    await user.selectOptions(
      scope,
      "metered_paid_producers_and_bounded_candidate",
    );
    await user.clear(budget);
    expect(experiment).toBeChecked();
    expect(launch).toBeDisabled();
    await user.type(budget, "5");
    await waitFor(() => expect(launch).toBeEnabled());
    await user.click(launch);
    expect(mutate.mock.calls[0]?.[0]).toEqual(
      expect.objectContaining({
        candidate_acquisition_intent: "bounded_experiment_voi_unknown",
        run_budget_scope: "metered_paid_producers_and_bounded_candidate",
        run_budget_usd: 5,
      }),
    );
  }, 15_000);

  it("keeps one editable required output and governance constraint when removing rows", async () => {
    const user = userEvent.setup();
    renderLaunchRunPage("/compose?mode=workflow");

    await screen.findAllByPlaceholderText(
      "pages.composer.expectedOutputKindPlaceholder",
    );

    await user.click(
      screen.getByRole("button", {
        name: /common.remove pages\.composer\.expectedOutputs 1/,
      }),
    );
    expect(
      screen.getAllByPlaceholderText(
        "pages.composer.expectedOutputKindPlaceholder",
      ),
    ).toHaveLength(1);

    await user.click(
      screen.getByRole("button", {
        name: /common.remove pages\.composer\.expectedOutputs 1/,
      }),
    );
    expect(
      screen.getAllByPlaceholderText(
        "pages.composer.expectedOutputKindPlaceholder",
      ),
    ).toHaveLength(1);
    expect(
      screen.getByPlaceholderText(
        "pages.composer.expectedOutputKindPlaceholder",
      ),
    ).toHaveValue("");

    await user.click(
      screen.getByRole("button", {
        name: /common.remove pages\.composer\.governanceConstraints 1/,
      }),
    );
    expect(
      screen.getAllByPlaceholderText(
        "pages.composer.constraintScopePlaceholder",
      ),
    ).toHaveLength(1);

    await user.click(
      screen.getByRole("button", {
        name: /common.remove pages\.composer\.governanceConstraints 1/,
      }),
    );
    expect(
      screen.getAllByPlaceholderText(
        "pages.composer.constraintScopePlaceholder",
      ),
    ).toHaveLength(1);
    expect(
      screen.getByPlaceholderText("pages.composer.constraintScopePlaceholder"),
    ).toHaveValue("");
  });

  it("keeps one editable required output and governance constraint in NL mode", async () => {
    const user = userEvent.setup();
    renderLaunchRunPage("/compose?mode=nl");

    await screen.findAllByPlaceholderText(
      "pages.composer.expectedOutputKindPlaceholder",
    );

    await user.click(
      screen.getByRole("button", {
        name: /common.remove pages\.composer\.expectedOutputs 1/,
      }),
    );
    await user.click(
      screen.getByRole("button", {
        name: /common.remove pages\.composer\.expectedOutputs 1/,
      }),
    );
    expect(
      screen.getAllByPlaceholderText(
        "pages.composer.expectedOutputKindPlaceholder",
      ),
    ).toHaveLength(1);
    expect(
      screen.getByPlaceholderText(
        "pages.composer.expectedOutputKindPlaceholder",
      ),
    ).toHaveValue("");

    await user.click(
      screen.getByRole("button", {
        name: /common.remove pages\.composer\.governanceConstraints 1/,
      }),
    );
    await user.click(
      screen.getByRole("button", {
        name: /common.remove pages\.composer\.governanceConstraints 1/,
      }),
    );
    expect(
      screen.getAllByPlaceholderText(
        "pages.composer.constraintScopePlaceholder",
      ),
    ).toHaveLength(1);
    await waitFor(() =>
      expect(
        screen.getByPlaceholderText(
          "pages.composer.constraintScopePlaceholder",
        ),
      ).toHaveValue(""),
    );
  });

  it("submits a full profile-qualified data-view request from the workflow composer", async () => {
    const workflowMutateMock = vi.fn();
    useLaunchRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate: workflowMutateMock,
    });

    const user = userEvent.setup();
    renderLaunchRunPage("/compose?mode=workflow");

    await user.click(
      screen.getByRole("radio", {
        name: "pages.composer.dataSource.view",
      }),
    );
    const dataSourceRef = screen.getByPlaceholderText(
      "pages.composer.placeholders.sha256",
    );
    await user.type(dataSourceRef, "sha256:short");
    const profile = `sha256:${"e".repeat(64)}`;
    const profileInput = screen.getByTestId("composer-data-source-profile");
    await user.type(profileInput, "short");

    const launchButton = screen.getByTestId("composer-launch-workflow");
    await waitFor(() => expect(launchButton).toBeDisabled());
    expect(
      screen.getByText(
        "Use sha256: followed by exactly 64 hexadecimal characters.",
      ),
    ).toBeInTheDocument();
    const summary = await screen.findByRole("region", {
      name: "pages.composer.invalidFields",
    });
    await user.click(
      within(summary).getByRole("button", {
        name: "pages.composer.dataSourceBinding",
      }),
    );
    expect(dataSourceRef).toHaveFocus();
    expect(dataSourceRef).toHaveAccessibleDescription(
      "Use sha256: followed by exactly 64 hexadecimal characters.",
    );
    await user.click(
      within(summary).getByRole("button", {
        name: "pages.composer.dataSource.profileSha256",
      }),
    );
    expect(profileInput).toHaveFocus();
    expect(profileInput).toHaveAccessibleDescription(
      "pages.composer.dataSource.profileSelectorInvalid",
    );
    expect(workflowMutateMock).not.toHaveBeenCalled();

    await user.clear(profileInput);
    await user.type(profileInput, profile);
    await user.clear(dataSourceRef);
    await user.type(dataSourceRef, VALID_ARTIFACT_ID);
    await waitFor(() => expect(launchButton).toBeEnabled());
    expect(
      screen.queryByRole("region", { name: "pages.composer.invalidFields" }),
    ).not.toBeInTheDocument();
    await user.click(launchButton);

    expect(workflowMutateMock).toHaveBeenCalledWith(
      expect.objectContaining({
        data_source: {
          data_view_request_ref: {
            artifact_id: VALID_ARTIFACT_ID,
            kind: "ir.data_view_request",
            media_type: "application/json",
            manifest_profile_sha256: profile,
          },
        },
        mode: "workflow",
      }),
      expect.any(Object),
    );
  }, 10_000);

  it("restores profile-qualified input bindings and submits the exact typed reference", async () => {
    const { open } = createDraftStorage();
    const scope = { tenantId: "tenant-a", userId: "reviewer-a" };
    const workflowMutateMock = vi.fn();
    useLaunchRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate: workflowMutateMock,
    });
    const writer = open();
    loadComposerDraftMock.mockImplementation(writer.loadResult);
    saveComposerDraftChangesMock.mockImplementation(writer.saveChanges);

    const user = userEvent.setup();
    const { unmount } = renderLaunchRunPage("/compose?mode=workflow");
    await user.click(
      screen.getByRole("radio", { name: "pages.composer.dataSource.bindings" }),
    );
    await user.type(
      screen.getByLabelText("pages.composer.dataSourceBinding"),
      VALID_ARTIFACT_ID,
    );
    const profileInput = screen.getByTestId("composer-data-source-profile");
    const launchButton = screen.getByTestId("composer-launch-workflow");
    await user.type(profileInput, "short");
    await waitFor(() => expect(launchButton).toBeDisabled());
    expect(profileInput).toHaveAccessibleDescription(
      "pages.composer.dataSource.profileSelectorInvalid",
    );
    expect(workflowMutateMock).not.toHaveBeenCalled();

    const profile = `sha256:${"e".repeat(64)}`;
    await user.clear(profileInput);
    await user.type(profileInput, profile);
    expect(await screen.findByText("pages.composer.draftSaved")).toBeVisible();
    unmount();
    useComposerDraftStore.getState().reset();

    const reader = open();
    await expect(reader.load(scope, "workflow:new")).resolves.toMatchObject({
      mode: "workflow",
      values: {
        dataSourceType: "bindings",
        dataSourceRef: VALID_ARTIFACT_ID,
        dataSourceProfileSha256: profile,
      },
    });
    loadComposerDraftMock.mockImplementation(reader.loadResult);
    saveComposerDraftChangesMock.mockImplementation(reader.saveChanges);
    renderLaunchRunPage("/compose?mode=workflow");
    expect(
      await screen.findByText("pages.composer.restoredDraftTitle"),
    ).toBeVisible();
    expect(
      screen.getByRole("radio", { name: "pages.composer.dataSource.bindings" }),
    ).toBeChecked();
    expect(screen.getByTestId("composer-data-source-profile")).toHaveValue(
      profile,
    );
    await user.click(screen.getByTestId("composer-launch-workflow"));
    expect(workflowMutateMock).toHaveBeenCalledWith(
      expect.objectContaining({
        data_source: {
          input_bindings_ref: {
            artifact_id: VALID_ARTIFACT_ID,
            kind: "foundry.input_bindings",
            media_type: "application/json",
            manifest_profile_sha256: profile,
          },
        },
        mode: "workflow",
      }),
      expect.any(Object),
    );
    expect(workflowMutateMock).toHaveBeenCalledTimes(1);

    await user.click(
      screen.getByRole("radio", { name: "pages.composer.dataSource.view" }),
    );
    expect(screen.getByTestId("composer-data-source-profile")).toHaveValue("");
  }, 10_000);

  it("shows a retained Workflow scope, saves only an explicit binding choice, and launches that exact profile", async () => {
    const runId = "R_082987df5af155bb";
    const exactBinding = {
      artifact_id:
        "sha256:cdb8077c43afffcfc140b9aed21f812d3ab846967d266abde8378184dd1cc77c",
      kind: "foundry.input_bindings",
      manifest_profile_sha256:
        "sha256:d9ca15ef6403540b2caf025ad63da2ed2d35f7e7dd3cfbeab65ca09e94319b17",
      media_type: "application/json",
    };
    useRunDetailsMock.mockReturnValue({
      data: {
        run: {
          retained_fabric_input_scope: {
            projection: {
              input_bindings_ref: exactBinding,
              observations: [
                {
                  binding_id: "fabric-opening-stock",
                  scope: {
                    population_ref: "population:treasury",
                    period_start: "2022-01-01",
                    period_end: "2022-12-31",
                  },
                  unit_id: "usd",
                },
              ],
            },
          },
        },
      },
    });
    useAuthzMock.mockReturnValue({
      status: "ready",
      sessionGeneration: readAuthSessionGeneration(),
      can: (permission: string) => permission === "runs.review",
      user: {
        tenant_id: "tenant-a",
        cell_id: "cell-a",
        user_id: "reviewer-a",
      },
    });
    const { open, put } = createDraftStorage();
    const writer = open();
    loadComposerDraftMock.mockImplementation(writer.loadResult);
    saveComposerDraftChangesMock.mockImplementation(writer.saveChanges);
    const launch = vi.fn();
    useLaunchRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate: launch,
    });
    const user = userEvent.setup();
    const path = `/compose?fromRun=${runId}`;
    const { unmount } = renderLaunchRunPage(path);
    const retained = await screen.findByRole("region", {
      name: "pages.composer.dataSource.retainedScopeTitle",
    });
    expect(useRunDetailsMock).toHaveBeenCalledWith(runId, {
      includeRetainedFabricInputScope: true,
    });
    expect(within(retained).getByText("population:treasury")).toBeVisible();
    expect(within(retained).getByText("2022-01-01 – 2022-12-31")).toBeVisible();
    expect(within(retained).getByText("usd")).toBeVisible();
    const source = screen.getByLabelText("pages.composer.dataSourceBinding");
    expect(source).toHaveValue("");
    expect(put).not.toHaveBeenCalled();
    expect(launch).not.toHaveBeenCalled();
    await user.click(
      within(retained).getByRole("button", {
        name: "pages.composer.dataSource.retainedScopeUse",
      }),
    );
    expect(source).toHaveValue(exactBinding.artifact_id);
    expect(screen.getByTestId("composer-data-source-profile")).toHaveValue(
      exactBinding.manifest_profile_sha256,
    );
    expect(await screen.findByText("pages.composer.draftSaved")).toBeVisible();
    expect(launch).not.toHaveBeenCalled();
    unmount();
    useComposerDraftStore.getState().reset();

    const fresh = open();
    await expect(
      fresh.load(
        { tenantId: "tenant-a", userId: "reviewer-a" },
        `workflow:${runId}`,
      ),
    ).resolves.toMatchObject({
      values: {
        dataSourceType: "bindings",
        dataSourceRef: exactBinding.artifact_id,
        dataSourceProfileSha256: exactBinding.manifest_profile_sha256,
      },
    });
    loadComposerDraftMock.mockImplementation(fresh.loadResult);
    saveComposerDraftChangesMock.mockImplementation(fresh.saveChanges);
    useRunDetailsMock.mockReturnValue({});
    renderLaunchRunPage(path);
    expect(
      await screen.findByText("pages.composer.restoredDraftTitle"),
    ).toBeVisible();
    expect(
      screen.queryByRole("region", {
        name: "pages.composer.dataSource.retainedScopeTitle",
      }),
    ).not.toBeInTheDocument();
    await user.click(screen.getByTestId("composer-launch-workflow"));
    expect(launch).toHaveBeenCalledWith(
      expect.objectContaining({
        data_source: { input_bindings_ref: exactBinding },
      }),
      expect.any(Object),
    );
    expect(launch).toHaveBeenCalledTimes(1);
  }, 10_000);

  it("submits the governed S2 input through Workflow Composer and opens the new run overview", async () => {
    const { open } = createDraftStorage();
    const firstOwner = open();
    loadComposerDraftMock.mockImplementation(firstOwner.loadResult);
    saveComposerDraftChangesMock.mockImplementation(firstOwner.saveChanges);
    const launch = vi.fn(
      (_request: unknown, options: { onSuccess: (data: unknown) => void }) =>
        options.onSuccess({ run_id: "new-s2-run", status: "accepted" }),
    );
    useLaunchRunMock.mockReturnValue({ isPending: false, mutate: launch });
    const user = userEvent.setup();
    const firstMount = renderLaunchRunPage("/compose?mode=workflow");
    await user.click(screen.getByTestId("composer-mode-workflow"));
    await user.click(
      screen.getByRole("radio", { name: "pages.composer.dataSource.bindings" }),
    );
    fireEvent.change(
      screen.getByPlaceholderText("pages.composer.placeholders.sha256"),
      { target: { value: VALID_ARTIFACT_ID } },
    );
    const input = { case_id: "new-design-case", search: { rounds: 2 } };
    const appendParam = async (row: number, key: string, value: string) => {
      await user.click(
        screen.getByRole("button", { name: "pages.composer.addParam" }),
      );
      fireEvent.change(
        screen.getByLabelText(`pages.composer.paramKey ${row}`),
        {
          target: { value: key },
        },
      );
      fireEvent.change(
        screen.getByLabelText(
          key === "layer2_s2_design_search_input"
            ? "pages.composer.policySearchObjectField"
            : "pages.composer.paramValue " + String(row),
        ),
        {
          target: { value },
        },
      );
    };
    await appendParam(1, "control_plane_transition", "workspace_loop");
    await appendParam(
      2,
      "workspace_operation_id",
      "phase2.refine.layer2_s2_design_search",
    );
    const launchButton = screen.getByTestId("composer-launch-workflow");
    await waitFor(() => expect(launchButton).toBeDisabled());
    expect(
      screen.getByText("pages.composer.policySearchObjectError"),
    ).toHaveRole("alert");

    await appendParam(3, "layer2_s2_design_search_input", "[]");
    const payload = screen.getByLabelText(
      "pages.composer.policySearchObjectField",
    );
    expect(payload).toHaveAttribute(
      "placeholder",
      "pages.composer.policySearchObjectPlaceholder",
    );
    expect(payload).toHaveAttribute("aria-invalid", "true");
    expect(payload).toHaveAccessibleDescription(
      "pages.composer.policySearchObjectError",
    );
    expect(launchButton).toBeDisabled();
    await user.click(launchButton);
    expect(launch).not.toHaveBeenCalled();

    expect(await screen.findByText("pages.composer.draftSaved")).toBeVisible();
    firstMount.unmount();
    useComposerDraftStore.getState().reset();

    const resumedOwner = open();
    loadComposerDraftMock.mockImplementation(resumedOwner.loadResult);
    saveComposerDraftChangesMock.mockImplementation(resumedOwner.saveChanges);
    renderLaunchRunPage("/compose?mode=workflow");
    expect(
      await screen.findByText("pages.composer.restoredDraftTitle"),
    ).toBeVisible();
    const resumedPayload = screen.getByLabelText(
      "pages.composer.policySearchObjectField",
    );
    expect(resumedPayload).toHaveValue("[]");
    expect(resumedPayload).toHaveAttribute("aria-invalid", "true");
    const resumedLaunch = screen.getByTestId("composer-launch-workflow");
    expect(resumedLaunch).toBeDisabled();
    expect(launch).not.toHaveBeenCalled();

    fireEvent.change(resumedPayload, {
      target: { value: JSON.stringify(input) },
    });
    await waitFor(() => expect(resumedLaunch).toBeEnabled());
    expect(resumedPayload).not.toHaveAttribute("aria-invalid");
    await user.click(screen.getByTestId("composer-launch-workflow"));
    expect(launch).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({
        mode: "workflow",
        params: expect.objectContaining({
          control_plane_transition: "workspace_loop",
          workspace_operation_id: "phase2.refine.layer2_s2_design_search",
          layer2_s2_design_search_input: input,
        }),
      }),
      expect.anything(),
    );
    expect(await screen.findByText("New S2 run overview")).toBeVisible();
  }, 10_000);

  it("restores an open two-district brief and keeps a changed priority with explicit unknowns", async () => {
    const { open } = createDraftStorage();
    const scope = { tenantId: "tenant-a", userId: "reviewer-a" };
    const firstOwner = open();
    loadComposerDraftMock.mockImplementation(firstOwner.loadResult);
    saveComposerDraftChangesMock.mockImplementation(firstOwner.saveChanges);
    const launch = vi.fn();
    useLaunchRunMock.mockReturnValue({ isPending: false, mutate: launch });
    const user = userEvent.setup();
    const firstMount = renderLaunchRunPage("/compose?mode=workflow");
    await user.click(screen.getByTestId("composer-mode-workflow"));
    await user.click(
      screen.getByRole("radio", { name: "pages.composer.dataSource.bindings" }),
    );
    await user.type(
      screen.getByPlaceholderText("pages.composer.placeholders.sha256"),
      VALID_ARTIFACT_ID,
    );
    await user.type(
      screen.getByTestId("composer-operator-brief"),
      "Compare access in North and South. The intersection is still unknown.",
    );

    const appendParam = async (row: number, key: string, value: string) => {
      await user.click(
        screen.getByRole("button", { name: "pages.composer.addParam" }),
      );
      fireEvent.change(
        screen.getByLabelText(`pages.composer.paramKey ${row}`),
        {
          target: { value: key },
        },
      );
      const valueLabel =
        key === "layer2_s2_design_search_input"
          ? "pages.composer.policySearchObjectField"
          : `pages.composer.paramValue ${row}`;
      fireEvent.change(screen.getByLabelText(valueLabel), {
        target: { value },
      });
    };
    const initialQuestion = {
      case_id: "open-two-district-access",
      districts: [
        { id: "north", observed_access: 0.4 },
        { id: "south", observed_access: 0.4 },
      ],
      target_access: 0.5,
      staffing_restriction: "no_new_hiring",
      unresolved_intersection: null,
      unreported_capacity: "",
      priority: "minimum_cost",
    };
    await appendParam(1, "control_plane_transition", "workspace_loop");
    await appendParam(
      2,
      "workspace_operation_id",
      "phase2.refine.layer2_s2_design_search",
    );
    await appendParam(
      3,
      "layer2_s2_design_search_input",
      JSON.stringify(initialQuestion),
    );
    expect(await screen.findByText("pages.composer.draftSaved")).toBeVisible();
    firstMount.unmount();
    useComposerDraftStore.getState().reset();

    const resumedOwner = open();
    loadComposerDraftMock.mockImplementation(resumedOwner.loadResult);
    saveComposerDraftChangesMock.mockImplementation(resumedOwner.saveChanges);
    renderLaunchRunPage("/compose?mode=workflow");
    expect(
      await screen.findByText("pages.composer.restoredDraftTitle"),
    ).toBeVisible();
    const restoredPayload = screen.getByLabelText(
      "pages.composer.policySearchObjectField",
    );
    expect(restoredPayload).toHaveValue(JSON.stringify(initialQuestion));

    const revisedQuestion = {
      ...initialQuestion,
      priority: "maximum_coverage",
    };
    fireEvent.change(restoredPayload, {
      target: { value: JSON.stringify(revisedQuestion) },
    });
    expect(await screen.findByText("pages.composer.draftSaved")).toBeVisible();
    await expect(open().load(scope, "workflow:new")).resolves.toMatchObject({
      values: {
        customParams: expect.arrayContaining([
          expect.objectContaining({
            key: "layer2_s2_design_search_input",
            value: JSON.stringify(revisedQuestion),
          }),
        ]),
      },
    });

    await user.click(screen.getByTestId("composer-launch-workflow"));
    expect(launch).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({
        mode: "workflow",
        params: expect.objectContaining({
          operator_intent:
            "Compare access in North and South. The intersection is still unknown.",
          layer2_s2_design_search_input: revisedQuestion,
        }),
      }),
      expect.any(Object),
    );
  }, 10_000);

  it("submits workflow launches and surfaces runtime API errors", async () => {
    const workflowMutateMock = vi.fn();
    useLaunchRunMock.mockReturnValue({
      error: new Error("Launch failed"),
      isPending: false,
      mutate: workflowMutateMock,
    });

    const user = userEvent.setup();
    renderLaunchRunPage("/compose?mode=workflow");

    await user.click(screen.getByTestId("composer-mode-workflow"));
    await user.click(
      screen.getByRole("radio", {
        name: "pages.composer.dataSource.bindings",
      }),
    );
    await user.type(
      screen.getByPlaceholderText("pages.composer.placeholders.sha256"),
      VALID_ARTIFACT_ID,
    );
    const policySpecRef = screen.getByLabelText("pages.composer.policySpecRef");
    await user.type(policySpecRef, "sha256:short");

    const launchButton = screen.getByTestId("composer-launch-workflow");
    await waitFor(() => expect(launchButton).toBeDisabled());
    expect(
      screen.getByText(
        "Use sha256: followed by exactly 64 hexadecimal characters.",
      ),
    ).toBeInTheDocument();
    expect(workflowMutateMock).not.toHaveBeenCalled();

    await user.clear(policySpecRef);
    await user.type(policySpecRef, VALID_ARTIFACT_ID);
    await waitFor(() => expect(launchButton).toBeEnabled());
    await user.click(launchButton);

    expect(workflowMutateMock).toHaveBeenCalledWith(
      expect.objectContaining({
        checkpoint_policy: "strict",
        data_source: {
          input_bindings_ref: VALID_ARTIFACT_ID,
        },
        mode: "workflow",
        policy_spec_ref: VALID_ARTIFACT_ID,
      }),
      expect.any(Object),
    );
    expect(screen.getByText(/Launch failed/)).toBeInTheDocument();
  }, 10_000);

  it("reopens one exact measured case only after explicit choice and binds its pointers", async () => {
    const { caseRecord, framing, framingRead, packet, paper } =
      mockMeasuredReplayReaders();
    framingRead.mockRestore();
    const readback = measuredProblemFramingReadback(
      caseRecord.framing_revision_ref,
      caseRecord.frame_scope_ref,
      framing.question,
      framing.frameId,
    );
    const get = vi
      .spyOn(runtimeApiClient, "GET")
      .mockImplementation(async (path) => {
        if (path !== "/api/v1/control/runs/nl/framing/{revision_id}") {
          throw new Error(`Unexpected measured framing GET: ${path}`);
        }
        return {
          data: readback,
          error: undefined,
          response: new Response(JSON.stringify(readback), {
            headers: { "Content-Type": "application/json" },
            status: 200,
          }),
        } as never;
      });
    useAuthzMock.mockReturnValue({
      status: "ready",
      sessionGeneration: readAuthSessionGeneration(),
      user: {
        tenant_id: "tenant-a",
        cell_id: "cell-a",
        user_id: "reviewer-a",
      },
    });
    const mutate = vi.fn();
    useLaunchNlRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate,
      recovery: { data: null, error: null },
    });
    const user = userEvent.setup();
    renderLaunchRunPage(measuredReplayEntry(packet));

    const apply = await screen.findByTestId("apply-measured-replay");
    const launch = screen.getByTestId("composer-launch-nl");
    expect(launch).toBeDisabled();
    const primaryProfile = screen.getByTestId("llm-profile-openai_primary");
    await user.click(primaryProfile);
    expect(primaryProfile).toHaveAttribute("aria-pressed", "true");
    expect(launch).toBeDisabled();
    await user.click(apply);

    expect(screen.getByTestId("composer-nl-brief")).toHaveValue(
      framing.question,
    );
    expect(screen.getByTestId("composer-nl-data-snapshot")).toHaveValue(
      caseRecord.data_snapshot_ref.artifact_id,
    );
    expect(screen.getByTestId("composer-nl-snapshot-profile")).toHaveValue(
      caseRecord.data_snapshot_ref.manifest_profile_sha256,
    );
    await waitFor(() => expect(launch).toBeEnabled());
    await user.click(launch);

    expect(mutate).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({
        context: {
          dynamic_text_policy: "source_text_only",
          locale_preference: "en",
          policy_capacity_candidate: {
            handoff_ref: caseRecord.capacity_handoff_ref,
            mode: "reopen_measured_v1",
            run_id: packet.run.run_id,
          },
          policy_problem_framing: {
            frame_id: framing.frameId,
            frame_scope_ref: framing.frameScopeRef,
            revision_ref: framing.revisionRef,
          },
        },
        data_source: {
          data_snapshot_ref: {
            artifact_id: caseRecord.data_snapshot_ref.artifact_id,
            kind: "fabric.data_snapshot",
            manifest_profile_sha256:
              caseRecord.data_snapshot_ref.manifest_profile_sha256,
            media_type: "application/json",
          },
        },
        request: framing.question,
      }),
      expect.any(Object),
    );
    const payload = mutate.mock.calls[0]?.[0] as Record<string, unknown>;
    expect(payload).not.toHaveProperty("comparison");
    expect(payload).not.toHaveProperty("context.comparison");
    expect(paper).toHaveBeenCalledWith(
      packet.run.run_id,
      `?manifest_artifact_id=${encodeURIComponent(packet.replay_pins.manifest_artifact_id)}&manifest_schema_version=${encodeURIComponent(packet.replay_pins.manifest_schema_version)}&paper_projection_rule_version=${encodeURIComponent(packet.replay_pins.paper_projection_rule_version)}&paper_projection_hash=${encodeURIComponent(packet.replay_pins.paper_projection_hash)}`,
      undefined,
      true,
    );
    expect(get).toHaveBeenCalledWith(
      "/api/v1/control/runs/nl/framing/{revision_id}",
      expect.objectContaining({
        cache: "no-store",
        params: {
          path: { revision_id: caseRecord.framing_revision_ref.artifact_id },
          query: {
            manifest_profile_sha256:
              caseRecord.framing_revision_ref.manifest_profile_sha256,
          },
        },
        signal: expect.any(AbortSignal),
      }),
    );
    paper.mockRestore();
    get.mockRestore();
  }, 15_000);

  it("does not silently restore a measured choice after its question changes and reverts", async () => {
    const { framing, framingRead, packet, paper } = mockMeasuredReplayReaders();
    useAuthzMock.mockReturnValue({
      status: "ready",
      sessionGeneration: readAuthSessionGeneration(),
      user: {
        tenant_id: "tenant-a",
        cell_id: "cell-a",
        user_id: "reviewer-a",
      },
    });
    const mutate = vi.fn();
    useLaunchNlRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate,
      recovery: { data: null, error: null },
    });
    const user = userEvent.setup();
    renderLaunchRunPage(measuredReplayEntry(packet));

    const primaryProfile = screen.getByTestId("llm-profile-openai_primary");
    await user.click(primaryProfile);
    expect(primaryProfile).toHaveAttribute("aria-pressed", "true");
    await user.click(await screen.findByTestId("apply-measured-replay"));
    const brief = screen.getByTestId("composer-nl-brief");
    const launch = screen.getByTestId("composer-launch-nl");
    await waitFor(() => expect(launch).toBeEnabled());
    await user.clear(brief);
    await user.type(brief, "A different question invalidates this selection.");
    await waitFor(() => expect(launch).toBeDisabled());
    await user.clear(brief);
    await user.type(brief, framing.question);

    await waitFor(() => expect(brief).toHaveValue(framing.question));
    expect(launch).toBeDisabled();
    expect(screen.getByTestId("apply-measured-replay")).toBeInTheDocument();
    await user.click(launch);
    expect(mutate).not.toHaveBeenCalled();
    paper.mockRestore();
    framingRead.mockRestore();
  }, 15_000);

  it.each([
    ["missing replay pins", "/compose?mode=nl&fromRun=run-1&reopenMeasured=1"],
    [
      "malformed replay pin",
      "/compose?mode=nl&fromRun=run-1&reopenMeasured=1&manifest_artifact_id=not-a-digest&manifest_schema_version=0.1.0&paper_projection_rule_version=policyos.runtime.run_paper.v1&paper_projection_hash=sha256%3Abbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    ],
  ])("does not fallback to a normal launch with %s", async (_label, entry) => {
    const { framingRead, paper } = mockMeasuredReplayReaders();
    useAuthzMock.mockReturnValue({
      status: "ready",
      sessionGeneration: readAuthSessionGeneration(),
      user: {
        tenant_id: "tenant-a",
        cell_id: "cell-a",
        user_id: "reviewer-a",
      },
    });
    const mutate = vi.fn();
    useLaunchNlRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate,
      recovery: { data: null, error: null },
    });
    const user = userEvent.setup();

    renderLaunchRunPage(entry);

    const primaryProfile = screen.getByTestId("llm-profile-openai_primary");
    await user.click(primaryProfile);
    expect(primaryProfile).toHaveAttribute("aria-pressed", "true");
    expect(
      screen.queryByTestId("apply-measured-replay"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("composer-launch-nl")).toBeDisabled();
    expect(framingRead).not.toHaveBeenCalled();
    expect(mutate).not.toHaveBeenCalled();
    paper.mockRestore();
    framingRead.mockRestore();
  });

  it("keeps reopening blocked when the pinned read is revoked", async () => {
    const { framingRead, packet, paper } = mockMeasuredReplayReaders();
    paper.mockReturnValue({
      data: undefined,
      error: new Error("Run paper read revoked"),
      isError: true,
      isFetching: false,
      isLoading: false,
    } as never);
    useAuthzMock.mockReturnValue({
      status: "ready",
      sessionGeneration: readAuthSessionGeneration(),
      user: {
        tenant_id: "tenant-a",
        cell_id: "cell-a",
        user_id: "reviewer-a",
      },
    });
    const mutate = vi.fn();
    useLaunchNlRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate,
      recovery: { data: null, error: null },
    });
    const user = userEvent.setup();

    renderLaunchRunPage(measuredReplayEntry(packet));

    const primaryProfile = screen.getByTestId("llm-profile-openai_primary");
    await user.click(primaryProfile);
    expect(primaryProfile).toHaveAttribute("aria-pressed", "true");
    expect(
      screen.queryByTestId("apply-measured-replay"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("composer-launch-nl")).toBeDisabled();
    expect(framingRead).not.toHaveBeenCalled();
    expect(mutate).not.toHaveBeenCalled();
    paper.mockRestore();
    framingRead.mockRestore();
  });

  it("clears a selected replay when the active Composer identity changes", async () => {
    const { framing, framingRead, packet, paper } = mockMeasuredReplayReaders();
    useAuthzMock.mockReturnValue({
      status: "ready",
      sessionGeneration: readAuthSessionGeneration(),
      user: {
        tenant_id: "tenant-a",
        cell_id: "cell-a",
        user_id: "reviewer-a",
      },
    });
    framingRead.mockImplementation(async (_revision, _scope, actor) => {
      if (actor.user_id !== "reviewer-a") {
        throw new Error("Measured framing belongs to another identity");
      }
      return framing;
    });
    const mutate = vi.fn();
    useLaunchNlRunMock.mockReturnValue({
      error: null,
      isPending: false,
      mutate,
      recovery: { data: null, error: null },
    });
    const user = userEvent.setup();
    renderLaunchRunPage(
      measuredReplayEntry(packet),
      <ComposerIdentityRerenderHarness />,
    );

    const primaryProfile = screen.getByTestId("llm-profile-openai_primary");
    await user.click(primaryProfile);
    expect(primaryProfile).toHaveAttribute("aria-pressed", "true");
    await user.click(await screen.findByTestId("apply-measured-replay"));
    await waitFor(() =>
      expect(screen.getByTestId("composer-launch-nl")).toBeEnabled(),
    );
    useAuthzMock.mockReturnValue({
      status: "ready",
      sessionGeneration: readAuthSessionGeneration(),
      user: {
        tenant_id: "tenant-a",
        cell_id: "cell-a",
        user_id: "reviewer-b",
      },
    });
    await user.click(screen.getByRole("button", { name: "Refresh identity" }));

    await waitFor(() =>
      expect(screen.getByTestId("composer-launch-nl")).toBeDisabled(),
    );
    await user.click(screen.getByTestId("composer-launch-nl"));
    expect(mutate).not.toHaveBeenCalled();
    paper.mockRestore();
    framingRead.mockRestore();
  }, 15_000);
});
