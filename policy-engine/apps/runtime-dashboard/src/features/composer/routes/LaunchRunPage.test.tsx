import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState, type ReactElement } from "react";

import { runtimeApiClient } from "@/api/client";
import type { ComposerDraftRecord } from "@/features/composer/state/composerDraftRepository";
import { useComposerDraftStore } from "@/features/composer/state/useComposerDraftStore";
import { renderRouteWithProviders } from "@/test/routes";

const {
  composerLabelMock,
  composerTMock,
  deleteComposerDraftMock,
  loadComposerDraftMock,
  saveComposerDraftMock,
  useAuthzMock,
  useMaybeAuthzMock,
  useCapabilitiesMock,
  useLaunchNlRunMock,
  useLaunchRunMock,
  useLlmProfilesMock,
} = vi.hoisted(() => ({
  composerLabelMock: vi.fn(
    (_namespace: string, value: string | null | undefined, fallback: string) =>
      fallback ?? value ?? "",
  ),
  composerTMock: vi.fn((key: string, payload?: Record<string, unknown>) => {
    if (key === "pages.composer.artifactIdInvalid") {
      return "Use sha256: followed by exactly 64 hexadecimal characters.";
    }
    return payload ? `${key}:${JSON.stringify(payload)}` : key;
  }),
  deleteComposerDraftMock: vi.fn(),
  loadComposerDraftMock: vi.fn(),
  saveComposerDraftMock: vi.fn(),
  useAuthzMock: vi.fn(),
  useMaybeAuthzMock: vi.fn(),
  useCapabilitiesMock: vi.fn(),
  useLaunchNlRunMock: vi.fn(),
  useLaunchRunMock: vi.fn(),
  useLlmProfilesMock: vi.fn(),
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

vi.mock("@/features/composer/state/composerDraftRepository", () => ({
  buildComposerDraftKey: (mode: string, fromRunId: string | null) =>
    `${mode}:${fromRunId ?? "new"}`,
  deleteComposerDraft: (...args: unknown[]) => deleteComposerDraftMock(...args),
  loadComposerDraft: (...args: unknown[]) => loadComposerDraftMock(...args),
  saveComposerDraft: (...args: unknown[]) => saveComposerDraftMock(...args),
}));

vi.mock("@/shared/i18n/LocaleProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/shared/i18n/LocaleProvider")
  >("@/shared/i18n/LocaleProvider");
  return {
    ...actual,
    useI18n: () => ({
      label: composerLabelMock,
      locale: "en",
      t: composerTMock,
    }),
  };
});

import LaunchRunPage from "@/features/composer/routes/LaunchRunPage";

const VALID_ARTIFACT_ID = `sha256:${"a".repeat(64)}`;

function renderLaunchRunPage(
  initialEntry = "/compose",
  element: ReactElement = <LaunchRunPage />,
) {
  return renderRouteWithProviders({
    element,
    path: "/compose",
    initialEntry,
    extraRoutes: [
      {
        path: "/runs/:runId/overview",
        element: <div>Run detail page</div>,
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

function deferred<Value>() {
  let resolve: (value: Value) => void = () => undefined;
  const promise = new Promise<Value>((resolvePromise) => {
    resolve = resolvePromise;
  });
  return { promise, resolve };
}

describe("LaunchRunPage", () => {
  beforeEach(() => {
    composerLabelMock.mockClear();
    composerTMock.mockClear();
    useComposerDraftStore.getState().reset();
    deleteComposerDraftMock.mockReset();
    loadComposerDraftMock.mockReset();
    loadComposerDraftMock.mockResolvedValue(null);
    saveComposerDraftMock.mockReset();
    saveComposerDraftMock.mockResolvedValue(true);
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
    useMaybeAuthzMock.mockReturnValue(null);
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
            description: "Primary reasoning model",
            display_name: "GPT-5.4",
            input_cost_per_mtoken_usd: 0.4,
            model_id: "openai/gpt-5.4",
            output_cost_per_mtoken_usd: 1.2,
            profile_id: "profile-1",
            provider: "OpenAI",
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

    renderLaunchRunPage();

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
        selectedLlmModels: ["openai/gpt-5.4"],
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
    await act(async () => {
      save.resolve(true);
      await Promise.resolve();
    });
    expect(useComposerDraftStore.getState().drafts).toEqual({});
  });

  it("does not report a failed composer write as restored local state", async () => {
    saveComposerDraftMock.mockResolvedValue(false);
    const user = userEvent.setup();
    renderLaunchRunPage();

    await user.type(screen.getByTestId("composer-nl-brief"), "Do not persist");
    await waitFor(() => expect(saveComposerDraftMock).toHaveBeenCalled());

    expect(useComposerDraftStore.getState().drafts).toEqual({});
    expect(
      screen.queryByText("pages.composer.restoredDraftTitle"),
    ).not.toBeInTheDocument();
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
    loadComposerDraftMock.mockReturnValue(load.promise);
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

  it("does not raise readiness from local model-count scoring", () => {
    useLlmProfilesMock.mockReturnValue({
      data: {
        profiles: Array.from({ length: 12 }, (_, index) => ({
          description: `Model ${index}`,
          display_name: `Model ${index}`,
          input_cost_per_mtoken_usd: 0.4,
          model_id: `provider/model-${index}`,
          output_cost_per_mtoken_usd: 1.2,
          profile_id: `profile-${index}`,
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
    await user.click(screen.getByTestId("llm-profile-openai/gpt-5.4"));
    await user.type(
      screen.getByPlaceholderText("pages.composer.modelPlaceholder"),
      "custom/model",
    );
    await user.click(
      screen.getByRole("button", { name: "pages.composer.addModel" }),
    );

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
        llm_models: ["openai/gpt-5.4", "custom/model"],
        max_parallel_models: 2,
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

  it("opens recovered A only on click and keeps the newer working draft B", async () => {
    const savedDraft = { current: null as ComposerDraftRecord | null };
    saveComposerDraftMock.mockImplementation(
      async (_scope: unknown, draft: ComposerDraftRecord) => {
        savedDraft.current = draft;
        return true;
      },
    );
    useMaybeAuthzMock.mockReturnValue({
      status: "ready",
      can: (permission: string) => permission === "runs.view",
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
            runId: "run-A",
            status: "admitted",
            producerEventIds: [],
          },
          attempt: {
            attempt_id: "a".repeat(32),
            status: "admitted",
            run_id: "run-A",
            job_id: "job-A",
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
      params: { path: { job_id: "job-A" } },
    });
    expect(get).toHaveBeenCalledWith("/api/v1/runs/{run_id}", {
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
        selectedLlmModels: ["openai/gpt-5.4"],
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
      await user.click(screen.getByTestId("llm-profile-openai/gpt-5.4"));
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
    await user.click(screen.getByTestId("llm-profile-openai/gpt-5.4"));
    await user.selectOptions(
      screen.getByLabelText("pages.composer.runBudgetScope.label"),
      "metered_paid_producers_and_bounded_candidate",
    );
    const budget = screen.getByLabelText("pages.composer.runBudgetUsd");
    const launch = screen.getByTestId("composer-launch-nl");
    await waitFor(() => expect(launch).toBeDisabled());
    expect(
      screen.getByText("pages.composer.runBudgetScope.limitedBudgetRequired"),
    ).toBeInTheDocument();
    expect(mutate).not.toHaveBeenCalled();
    await user.type(budget, "5");
    await waitFor(() => expect(launch).toBeEnabled());
    await user.click(launch);
    expect(mutate.mock.calls[0]?.[0]).toEqual(
      expect.objectContaining({
        run_budget_usd: 5,
        run_budget_scope: "metered_paid_producers_and_bounded_candidate",
      }),
    );
  }, 15_000);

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
    await user.click(screen.getByTestId("llm-profile-openai/gpt-5.4"));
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
    expect(
      screen.getByPlaceholderText("pages.composer.constraintScopePlaceholder"),
    ).toHaveValue("");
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
    await user.type(
      screen.getByTestId("composer-data-source-profile"),
      profile,
    );

    const launchButton = screen.getByTestId("composer-launch-workflow");
    await waitFor(() => expect(launchButton).toBeDisabled());
    expect(
      screen.getByText(
        "Use sha256: followed by exactly 64 hexadecimal characters.",
      ),
    ).toBeInTheDocument();
    expect(workflowMutateMock).not.toHaveBeenCalled();

    await user.clear(dataSourceRef);
    await user.type(dataSourceRef, VALID_ARTIFACT_ID);
    await waitFor(() => expect(launchButton).toBeEnabled());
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
});
