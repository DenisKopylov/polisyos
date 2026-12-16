import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useEffect, useState } from "react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";

import {
  scopedArtifactReadKey,
  useArtifactReadScope,
} from "@/api/hooks/useArtifactReadScope";
import { useArtifactContent } from "@/api/hooks/useArtifactContent";
import { queryKeys } from "@/api/queryKeys";
import type { components } from "@/api/types";
import { WorkspaceBoundary } from "@/app/routes/WorkspaceBoundary";
import ArtifactsTab from "@/features/runs/routes/tabs/ArtifactsTab";
import { evidenceArtifactRefKey } from "@/shared/lib/domain/evidence";
import { createAppRenderHarness, renderWithProviders } from "@/test/render";

const contentGet = vi.hoisted(() => vi.fn());

vi.mock("@/api/client", () => ({
  runtimeApiClient: {
    GET: (path: string, options: unknown) =>
      path === "/api/v1/artifacts/{artifact_id}/content"
        ? contentGet(options)
        : Promise.resolve({
            data: undefined,
            error: {},
            response: new Response(null, { status: 404 }),
          }),
  },
}));

vi.mock("@/features/runs/context/RunInspectorContext", () => ({
  useRunInspector: () => ({ artifactRefs: [selectedRef] }),
}));

const selectedRef = {
  artifact_id: `sha256:${"a".repeat(64)}`,
  kind: "test.bounded_preview",
  manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
  media_type: "application/json",
};
const otherRef = {
  ...selectedRef,
  manifest_profile_sha256: `sha256:${"c".repeat(64)}`,
};
const maxBytes = 256 * 1024;
const selectedQueryPrefix = queryKeys.artifactContent(selectedRef, maxBytes);

const selectedData = {
  meta: {
    generated_at: "2026-03-10T08:00:00Z",
    request_id: "req_0123456789abcdef",
    source_kinds: [],
  },
  artifact: {
    ...selectedRef,
    canon_read_status: "not_evaluated",
    max_bytes: maxBytes,
    mode: "json",
    preview: { witness: "covered saved result" },
    size_bytes: 4096,
    truncated: false,
  },
} satisfies components["schemas"]["ArtifactContentResponse"];

function contentSuccess() {
  return {
    data: selectedData,
    error: undefined,
    response: new Response(null, { status: 200 }),
  };
}

function contentError(status: number, code: string) {
  return {
    data: undefined,
    error: {
      code,
      status,
      status_code: status,
      detail: "Controlled read outcome",
    },
    response: new Response(null, { status }),
  };
}

function selectedContentKey(queryClient: QueryClient) {
  const [entry] = queryClient
    .getQueryCache()
    .findAll({ queryKey: selectedQueryPrefix });
  if (!entry) throw new Error("Expected a cached selected content read");
  return entry.queryKey;
}

function renderArtifactTab() {
  const { queryClient, baseWrapper: Providers } = createAppRenderHarness();
  const router = createMemoryRouter(
    [
      {
        path: "/runs/:runId/artifacts",
        element: (
          <Providers>
            <WorkspaceBoundary workspaceKey="runsDecisions">
              <ArtifactsTab />
            </WorkspaceBoundary>
          </Providers>
        ),
      },
    ],
    { initialEntries: ["/runs/fg44/artifacts"] },
  );
  render(<RouterProvider router={router} />);
  return queryClient;
}

const causalPacket = { ...selectedRef, kind: "scientist.decision_packet" };
const NAKED_EXPORT_ID = "decision-export-cache-id";
const NAKED_EXPORT_PROFILE = `sha256:${"f".repeat(64)}`;

function nakedExportContent(status: string) {
  return {
    meta: {
      generated_at: "2026-12-15T10:00:00Z",
      request_id: "decision-export-cache-read",
      source_kinds: [],
    },
    artifact: {
      artifact_id: NAKED_EXPORT_ID,
      canon_read_status: "declared_bytes_conformant",
      kind: "scientist.decision_grade_export",
      manifest_profile_sha256: NAKED_EXPORT_PROFILE,
      max_bytes: 65536,
      media_type: "application/json",
      mode: "json",
      preview: { current_card: { decision_status: status } },
      size_bytes: 1024,
      truncated: false,
    },
  } satisfies components["schemas"]["ArtifactContentResponse"];
}

function ArtifactContentCacheSeed() {
  const queryClient = useQueryClient();
  const scope = useArtifactReadScope();
  const [seeded, setSeeded] = useState(false);
  useEffect(() => {
    if (!scope) return;
    queryClient.setQueryData(
      scopedArtifactReadKey(
        queryKeys.artifactContent(NAKED_EXPORT_ID, null),
        scope,
      ),
      nakedExportContent("stale"),
    );
    setSeeded(true);
  }, [queryClient, scope]);
  return (
    <span>{seeded ? "cached export seeded" : "seeding export cache"}</span>
  );
}

function NakedExportReadProbe() {
  const query = useArtifactContent(NAKED_EXPORT_ID);
  const preview = query.data?.artifact.preview;
  const currentCard =
    typeof preview === "object" && preview !== null
      ? (preview as Record<string, unknown>).current_card
      : null;
  const status =
    typeof currentCard === "object" && currentCard !== null
      ? (currentCard as Record<string, unknown>).decision_status
      : null;
  return <span>{typeof status === "string" ? status : "pending"}</span>;
}

function CandidateReadProbe({ mode }: { mode: "only" | "fallback" }) {
  const query = useArtifactContent(causalPacket, {
    candidateCausalPreview: mode,
  });
  const status =
    query.data?.artifact.decision_packet_preview?.causal_projection_status;
  return (
    <span>
      {query.isError
        ? "Candidate read refused"
        : typeof status === "string"
          ? status
          : null}
    </span>
  );
}

describe("artifact content read authority", () => {
  beforeEach(() => {
    contentGet.mockReset();
    contentGet.mockImplementation(async () => contentSuccess());
    vi.spyOn(console, "error").mockImplementation(() => undefined);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("refetches cached ID-only content before presenting a decision-grade export", async () => {
    contentGet.mockResolvedValueOnce({
      data: nakedExportContent("valid"),
      error: undefined,
      response: new Response(null, { status: 200 }),
    });
    const { queryClient, baseWrapper: Providers } = createAppRenderHarness();
    const rendered = render(
      <Providers>
        <ArtifactContentCacheSeed />
      </Providers>,
    );
    expect(await screen.findByText("cached export seeded")).toBeVisible();

    rendered.rerender(
      <Providers>
        <NakedExportReadProbe />
      </Providers>,
    );

    expect(await screen.findByText("valid")).toBeVisible();
    expect(contentGet).toHaveBeenCalledTimes(1);
    expect(contentGet).toHaveBeenCalledWith(
      expect.objectContaining({
        params: expect.objectContaining({
          path: { artifact_id: NAKED_EXPORT_ID },
        }),
      }),
    );
    const cachedReads = queryClient.getQueryCache().findAll({
      queryKey: ["runtime", "artifact", NAKED_EXPORT_ID, "content"],
    });
    expect(cachedReads).toHaveLength(1);
    expect(cachedReads[0]?.state.data).toMatchObject({
      artifact: { preview: { current_card: { decision_status: "valid" } } },
    });
  });

  it.each(["only", "fallback"] as const)(
    "requests the exact candidate in %s mode without accepting raw preview",
    async (mode) => {
      if (mode === "fallback") {
        contentGet.mockResolvedValueOnce(
          contentError(409, "authority_surface_admission_blocked"),
        );
      }
      const response = contentSuccess();
      contentGet.mockResolvedValueOnce({
        ...response,
        data: {
          ...response.data,
          artifact: {
            ...response.data.artifact,
            ...causalPacket,
            canon_read_status: "declared_bytes_conformant",
            preview: null,
            decision_packet_preview: {
              causal_projection_status: "not_established",
              causal: null,
            },
          },
        },
      });
      renderWithProviders(<CandidateReadProbe mode={mode} />);
      expect(await screen.findByText("not_established")).toBeVisible();
      expect(contentGet).toHaveBeenCalledTimes(mode === "only" ? 1 : 2);
      expect(contentGet).toHaveBeenLastCalledWith(
        expect.objectContaining({
          params: {
            path: { artifact_id: causalPacket.artifact_id },
            query: expect.objectContaining({
              manifest_profile_sha256: causalPacket.manifest_profile_sha256,
              candidate_causal_preview: true,
            }),
          },
        }),
      );
    },
  );

  it("withholds raw content from an otherwise matching candidate response", async () => {
    const response = contentSuccess();
    contentGet.mockResolvedValueOnce({
      ...response,
      data: {
        ...response.data,
        artifact: {
          ...response.data.artifact,
          ...causalPacket,
          canon_read_status: "declared_bytes_conformant",
          decision_packet_preview: { causal_projection_status: "reconciled" },
        },
      },
    });
    renderWithProviders(<CandidateReadProbe mode="only" />);
    expect(await screen.findByText("Candidate read refused")).toBeVisible();
    expect(contentGet).toHaveBeenCalledTimes(1);
  });

  it.each([
    { causal_projection_status: "reconciled", causal: null },
    { causal_projection_status: "reconciled", causal: [] },
    {
      causal_projection_status: "not_established",
      causal: { point_estimate: 7 },
    },
    {
      causal_projection_status: "legacy_default",
      causal: { point_estimate: 7 },
    },
  ])(
    "refuses an incompatible candidate sidecar $causal_projection_status",
    async (sidecar) => {
      const response = contentSuccess();
      contentGet.mockResolvedValueOnce({
        ...response,
        data: {
          ...response.data,
          artifact: {
            ...response.data.artifact,
            ...causalPacket,
            canon_read_status: "declared_bytes_conformant",
            preview: null,
            decision_packet_preview: sidecar,
          },
        },
      });
      renderWithProviders(<CandidateReadProbe mode="only" />);
      expect(await screen.findByText("Candidate read refused")).toBeVisible();
      expect(contentGet).toHaveBeenCalledTimes(1);
    },
  );

  it("keeps an ordinary tenant denial as a refusal in fallback mode", async () => {
    contentGet.mockResolvedValueOnce(
      contentError(403, "artifact_tenant_mismatch"),
    );
    renderWithProviders(<CandidateReadProbe mode="fallback" />);
    expect(await screen.findByText("Candidate read refused")).toBeVisible();
    expect(contentGet).toHaveBeenCalledTimes(1);
  });

  it.each([
    [403, "artifact_tenant_mismatch"],
    [404, "artifact_manifest_profile_not_found"],
    [409, "authority_surface_admission_blocked"],
  ])(
    "withdraws an older preview when revalidation returns %s %s",
    async (status, code) => {
      const user = userEvent.setup();
      const queryClient = renderArtifactTab();
      expect(
        await screen.findByRole("link", { name: "Open artifact" }),
      ).toBeVisible();
      const selectedQueryKey = selectedContentKey(queryClient);
      const otherQueryKey = [
        ...queryKeys.artifactContent(otherRef, maxBytes),
        selectedQueryKey.at(-1),
      ];
      const otherData = {
        ...selectedData,
        artifact: { ...selectedData.artifact, ...otherRef },
      };
      queryClient.setQueryData(otherQueryKey, otherData);

      contentGet.mockResolvedValueOnce(contentError(status, code));
      await act(async () => {
        await queryClient.refetchQueries({
          queryKey: selectedQueryKey,
          exact: true,
        });
      });

      expect(
        await screen.findByText("Unable to load artifact preview"),
      ).toBeVisible();
      expect(
        screen.queryByRole("link", { name: "Open artifact" }),
      ).not.toBeInTheDocument();
      expect(
        screen.getByTestId(
          `artifact-card-${encodeURIComponent(evidenceArtifactRefKey(selectedRef))}`,
        ),
      ).toBeVisible();
      expect(queryClient.getQueryData(selectedQueryKey)).toBeUndefined();
      expect(queryClient.getQueryData(otherQueryKey)).toEqual(otherData);

      contentGet.mockResolvedValueOnce(
        contentError(503, "service_unavailable"),
      );
      await user.click(screen.getByRole("button", { name: "Retry" }));
      expect(
        await screen.findByText("Unable to load artifact preview"),
      ).toBeVisible();
      expect(
        screen.queryByRole("link", { name: "Open artifact" }),
      ).not.toBeInTheDocument();
      expect(queryClient.getQueryState(selectedQueryKey)).toMatchObject({
        error: { status: 503 },
      });
      expect(queryClient.getQueryData(selectedQueryKey)).toBeUndefined();

      await user.click(screen.getByRole("button", { name: "Retry" }));
      expect(
        await screen.findByRole("link", { name: "Open artifact" }),
      ).toBeVisible();
      expect(queryClient.getQueryData(selectedQueryKey)).toEqual(selectedData);
      expect(contentGet).toHaveBeenCalledTimes(4);
      expect(contentGet).toHaveBeenLastCalledWith({
        params: {
          path: { artifact_id: selectedRef.artifact_id },
          query: {
            manifest_profile_sha256: selectedRef.manifest_profile_sha256,
            max_bytes: maxBytes,
          },
        },
        signal: expect.any(AbortSignal),
      });
    },
  );

  it.each([
    [503, "service_unavailable"],
    [409, "transient_read_conflict"],
  ])(
    "keeps earlier authorized content during a transient %s %s",
    async (status, code) => {
      const queryClient = renderArtifactTab();
      expect(
        await screen.findByRole("link", { name: "Open artifact" }),
      ).toBeVisible();
      const selectedQueryKey = selectedContentKey(queryClient);
      contentGet.mockResolvedValueOnce(contentError(status, code));
      await act(async () => {
        await queryClient.refetchQueries({
          queryKey: selectedQueryKey,
          exact: true,
        });
      });

      expect(queryClient.getQueryState(selectedQueryKey)).toMatchObject({
        status: "error",
        data: selectedData,
      });
      expect(screen.getByRole("link", { name: "Open artifact" })).toBeVisible();
      expect(
        screen.queryByText("Unable to load artifact preview"),
      ).not.toBeInTheDocument();
    },
  );

  it("keeps a newer successful read when an older aborted request responds with denial", async () => {
    const queryClient = renderArtifactTab();
    expect(
      await screen.findByRole("link", { name: "Open artifact" }),
    ).toBeVisible();

    const selectedQueryKey = selectedContentKey(queryClient);
    const oldSignals: AbortSignal[] = [];
    let completeOldRead: (
      result: ReturnType<typeof contentError>,
    ) => void = () => undefined;
    const oldResponse = new Promise<ReturnType<typeof contentError>>(
      (resolve) => {
        completeOldRead = resolve;
      },
    );
    contentGet.mockImplementationOnce((options: { signal: AbortSignal }) => {
      oldSignals.push(options.signal);
      return oldResponse;
    });
    const olderRefetch = queryClient.refetchQueries({
      queryKey: selectedQueryKey,
      exact: true,
    });
    await waitFor(() => expect(oldSignals).toHaveLength(1));

    await act(async () => {
      await queryClient.refetchQueries({
        queryKey: selectedQueryKey,
        exact: true,
      });
    });
    expect(oldSignals[0]?.aborted).toBe(true);
    await act(async () => {
      completeOldRead(contentError(403, "artifact_tenant_mismatch"));
      await olderRefetch;
    });

    expect(queryClient.getQueryState(selectedQueryKey)).toMatchObject({
      status: "success",
      data: selectedData,
    });
    expect(screen.getByRole("link", { name: "Open artifact" })).toBeVisible();
    expect(
      screen.queryByText("Unable to load artifact preview"),
    ).not.toBeInTheDocument();
  });
});
