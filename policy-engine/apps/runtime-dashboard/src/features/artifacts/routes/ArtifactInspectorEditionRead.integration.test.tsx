import type { QueryClient } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { Link } from "react-router-dom";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";

import { queryKeys } from "@/api/queryKeys";
import { buildArtifactHref } from "@/features/artifacts/domain/searchParams";
import { artifactRoute, artifactRouteModule } from "@/features/artifacts/route";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { renderRouteWithProviders } from "@/test/routes";

// Node Request needs an absolute base URL for the real Dashboard client.
vi.hoisted(() => {
  vi.stubEnv("VITE_RUNTIME_API_URL", "http://localhost");
});
afterAll(() => vi.unstubAllEnvs());

const artifactId = "sha256:" + "a".repeat(64);
const missingInputId = "sha256:" + "d".repeat(64);
const historical = {
  artifact_id: artifactId,
  manifest_profile_sha256: "sha256:" + "b".repeat(64),
  kind: "fabric.data_snapshot",
  media_type: "application/json",
};
const current = {
  ...historical,
  manifest_profile_sha256: "sha256:" + "c".repeat(64),
};
const meta = {
  generated_at: "2026-12-02T12:00:00Z",
  request_id: "artifact-edition-read",
  source_kinds: ["core_run"],
};

type HistoricalState =
  | "available"
  | "missing"
  | "inaccessible"
  | "substituted"
  | "substituted_content";
type ArtifactLeaf = "manifest" | "content" | "lineage";

function installEditionReaders(initialState: HistoricalState = "available") {
  let historicalState = initialState;
  const requests: { leaf: ArtifactLeaf; profile: string | null }[] = [];

  function readEdition(leaf: ArtifactLeaf, request: Request) {
    const url = new URL(request.url);
    const profile = url.searchParams.get("manifest_profile_sha256");
    requests.push({ leaf, profile });
    const selected = profile === historical.manifest_profile_sha256;
    if (selected && historicalState === "missing") {
      return HttpResponse.json(
        {
          status: 404,
          status_code: 404,
          detail: "Selected artifact manifest profile is unavailable",
          code: "artifact_manifest_profile_not_found",
        },
        { status: 404 },
      );
    }
    if (selected && historicalState === "inaccessible" && leaf === "content") {
      return HttpResponse.json(
        {
          status: 403,
          status_code: 403,
          detail: "The selected artifact is outside the current access scope",
          code: "artifact_tenant_mismatch",
        },
        { status: 403 },
      );
    }
    const substituted =
      historicalState === "substituted" ||
      (historicalState === "substituted_content" && leaf === "content");
    const ref = selected && !substituted ? historical : current;

    if (leaf === "manifest") {
      return HttpResponse.json({
        meta,
        artifact: {
          ...ref,
          byte_size: 2048,
          created_at: "2026-11-29T12:00:00Z",
          schema_name: "polisyos.core.DataSnapshot",
          schema_version: "0.2.0",
          producer_component: "fabric",
          integrity_sha256: artifactId,
        },
      });
    }
    if (leaf === "lineage") {
      return HttpResponse.json({
        meta,
        lineage: {
          root_artifact_ids: [artifactId],
          root_artifact_refs: [ref],
          total_nodes: 2,
          total_edges: 1,
          total_size_bytes: 2048,
          is_complete: false,
          missing_artifact_ids: [missingInputId],
          nodes: [
            { ...ref, depth: 0, status: "ok", byte_size: 2048 },
            {
              artifact_id: missingInputId,
              depth: 1,
              status: "missing",
              byte_size: 0,
            },
          ],
          edges: [
            {
              parent_artifact_id: artifactId,
              parent_manifest_profile_sha256: ref.manifest_profile_sha256,
              child_artifact_id: missingInputId,
              role: "data_ref",
            },
          ],
        },
      });
    }
    return HttpResponse.json({
      meta,
      artifact: {
        ...ref,
        mode: "json",
        canon_read_status: "declared_bytes_conformant",
        size_bytes: 2048,
        max_bytes: 65536,
        truncated: false,
        preview: {
          data_ref: {
            artifact_id: missingInputId,
            kind: "fabric.retrieval_payload",
            media_type: "application/json",
          },
          stats: { rows: 120 },
        },
      },
    });
  }

  server.use(
    http.get("*/api/v1/artifacts/:artifactId", ({ request }) =>
      readEdition("manifest", request),
    ),
    http.get("*/api/v1/artifacts/:artifactId/content", ({ request }) =>
      readEdition("content", request),
    ),
    http.get("*/api/v1/artifacts/:artifactId/lineage", ({ request }) =>
      readEdition("lineage", request),
    ),
  );

  return {
    requests,
    setHistoricalState(state: HistoricalState) {
      historicalState = state;
    },
  };
}

function mountEditionReader(initialRef = historical) {
  return renderRouteWithProviders({
    path: "/" + artifactRouteModule.path,
    initialEntry: buildArtifactHref(artifactId, { artifactRef: initialRef }),
    element: (
      <>
        <nav aria-label="Edition choices">
          <Link to={buildArtifactHref(artifactId, { artifactRef: historical })}>
            Open historical version
          </Link>
          <Link to={buildArtifactHref(artifactId, { artifactRef: current })}>
            Open current version
          </Link>
        </nav>
        {artifactRoute.element}
      </>
    ),
  });
}

function historicalContent(client: QueryClient) {
  return client
    .getQueriesData({ queryKey: queryKeys.artifactContent(historical, 65536) })
    .map(([, data]) => data);
}

async function expectEdition(expected: typeof historical) {
  expect(await screen.findByText(/"rows": 120/)).toBeVisible();
  await waitFor(() =>
    expect(screen.getByTestId("artifact-resolved-profile")).toHaveTextContent(
      expected.manifest_profile_sha256,
    ),
  );
  expect(screen.getByTestId("artifact-reference-selection")).toHaveTextContent(
    expected.manifest_profile_sha256,
  );
}

describe("Artifact Inspector edition read", () => {
  beforeAll(async () => {
    // Compile the lazy route before measuring the selected edition's response.
    await import("@/features/artifacts/routes/ArtifactInspectorPage");
  });

  it("opens coincident versions only when their full references are selected", async () => {
    const { requests } = installEditionReaders();
    const user = userEvent.setup();
    mountEditionReader(current);
    await expectEdition(current);
    expect(requests.map(({ profile }) => profile)).toEqual([
      current.manifest_profile_sha256,
      current.manifest_profile_sha256,
    ]);

    await user.click(
      screen.getByRole("link", { name: "Open historical version" }),
    );
    await expectEdition(historical);
    expect(requests.slice(2).map(({ profile }) => profile)).toEqual([
      historical.manifest_profile_sha256,
      historical.manifest_profile_sha256,
    ]);
  });

  it("reports an unavailable exact edition instead of suggesting a default view", async () => {
    const { requests } = installEditionReaders("missing");
    mountEditionReader();
    expect(
      await screen.findByText("Unable to load artifact manifest"),
    ).toBeVisible();
    expect(
      screen.getByTestId("artifact-reference-selection"),
    ).toHaveTextContent(historical.manifest_profile_sha256);
    expect(screen.getByTestId("artifact-resolved-profile")).toHaveTextContent(
      "Unavailable",
    );
    expect(screen.queryByText(/No profile selector/)).not.toBeInTheDocument();
    expect(
      screen.getAllByText("Check the link or identifier, then reload.").length,
    ).toBeGreaterThan(0);
    expect(screen.queryByText(/"rows": 120/)).not.toBeInTheDocument();
    expect(
      requests.every(
        ({ profile }) => profile === historical.manifest_profile_sha256,
      ),
    ).toBe(true);
  });

  it("withdraws earlier content when the exact selected profile disappears", async () => {
    const reader = installEditionReaders();
    const { queryClient } = mountEditionReader();
    await expectEdition(historical);
    expect(historicalContent(queryClient)).toEqual([expect.anything()]);
    reader.setHistoricalState("missing");

    await act(async () => {
      await Promise.all([
        queryClient.refetchQueries({
          queryKey: queryKeys.artifactManifest(historical),
        }),
        queryClient.refetchQueries({
          queryKey: queryKeys.artifactContent(historical, 65536),
        }),
      ]);
    });

    await waitFor(() =>
      expect(screen.getByTestId("artifact-resolved-profile")).toHaveTextContent(
        "Unavailable",
      ),
    );
    await waitFor(() =>
      expect(screen.queryByText(/"rows": 120/)).not.toBeInTheDocument(),
    );
    expect(historicalContent(queryClient)).toEqual([undefined]);
    expect(
      reader.requests.every(
        ({ profile }) => profile === historical.manifest_profile_sha256,
      ),
    ).toBe(true);
  });

  it("preserves the selected manifest while explaining denied content and the next action", async () => {
    const { requests } = installEditionReaders("inaccessible");
    mountEditionReader();
    expect(
      await screen.findByText("This request needs different access."),
    ).toBeVisible();
    expect(
      screen.getByText(
        "Check your sign-in and permissions before trying again.",
      ),
    ).toBeVisible();
    await waitFor(() =>
      expect(screen.getByTestId("artifact-resolved-profile")).toHaveTextContent(
        historical.manifest_profile_sha256,
      ),
    );
    expect(screen.queryByText(/"rows": 120/)).not.toBeInTheDocument();
    expect(
      requests.every(
        ({ profile }) => profile === historical.manifest_profile_sha256,
      ),
    ).toBe(true);
  });

  it("refuses V2 returned under a V1 selector and opens V2 only by explicit request", async () => {
    const { requests } = installEditionReaders("substituted");
    const user = userEvent.setup();
    const { queryClient } = mountEditionReader();

    expect(
      await screen.findByTestId("artifact-profile-mismatch-manifest"),
    ).toHaveTextContent(
      "The resolved artifact view does not match the selected full reference.",
    );
    // The rejected manifest must prevent a content read in the first place.
    expect(requests).toEqual([
      { leaf: "manifest", profile: historical.manifest_profile_sha256 },
    ]);
    expect(
      historicalContent(queryClient).filter((value) => value !== undefined),
    ).toEqual([]);
    expect(screen.getByTestId("artifact-resolved-profile")).toHaveTextContent(
      "Unavailable",
    );
    expect(screen.queryByText(/"rows": 120/)).not.toBeInTheDocument();
    expect(
      requests.every(
        ({ profile }) => profile === historical.manifest_profile_sha256,
      ),
    ).toBe(true);

    await user.click(
      screen.getByRole("link", { name: "Open current version" }),
    );
    await expectEdition(current);
  });

  it("rejects V2 content on the first read after a matching V1 manifest", async () => {
    const reader = installEditionReaders("substituted_content");
    const { queryClient } = mountEditionReader();
    expect(
      await screen.findByTestId("artifact-profile-mismatch-content"),
    ).toBeVisible();
    expect(reader.requests).toEqual([
      { leaf: "manifest", profile: historical.manifest_profile_sha256 },
      { leaf: "content", profile: historical.manifest_profile_sha256 },
    ]);
    expect(historicalContent(queryClient)).toEqual([undefined]);
    expect(screen.queryByText(/"rows": 120/)).not.toBeInTheDocument();
  });

  it("withdraws cached V1 content when the refreshed content claims V2", async () => {
    const reader = installEditionReaders();
    const { queryClient } = mountEditionReader();
    await expectEdition(historical);
    expect(historicalContent(queryClient)).toEqual([expect.anything()]);
    reader.setHistoricalState("substituted_content");
    const contentKey = queryKeys.artifactContent(historical, 65536);

    await act(async () => {
      await queryClient.refetchQueries({ queryKey: contentKey });
    });

    expect(
      await screen.findByTestId("artifact-profile-mismatch-content"),
    ).toBeVisible();
    expect(screen.getByTestId("artifact-resolved-profile")).toHaveTextContent(
      historical.manifest_profile_sha256,
    );
    expect(historicalContent(queryClient)).toEqual([undefined]);
    expect(screen.queryByText(/"rows": 120/)).not.toBeInTheDocument();
    expect(reader.requests.at(-1)).toEqual({
      leaf: "content",
      profile: historical.manifest_profile_sha256,
    });
  });

  it("requires a fresh exact-profile read for a different verified reader", async () => {
    installEditionReaders();
    const { queryClient } = mountEditionReader();
    await expectEdition(historical);
    const contentPrefix = queryKeys.artifactContent(historical, 65536);
    queryClient.setQueryDefaults(contentPrefix, { staleTime: 30_000 });
    const priorReads = queryClient.getQueriesData({ queryKey: contentPrefix });
    expect(priorReads).toHaveLength(1);
    expect(priorReads[0]?.[1]).toBeDefined();

    let finishRead: () => void = () => undefined;
    const pendingRead = new Promise<void>((resolve) => {
      finishRead = resolve;
    });
    const requestedProfiles: (string | null)[] = [];
    server.use(
      http.get("*/api/v1/auth/me", () =>
        HttpResponse.json({
          ...TEST_AUTH_ME_RESPONSE,
          user_id: "test-current-reader",
          tenant_id: "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
          cell_id: "cell-b",
        }),
      ),
      http.get(
        "*/api/v1/artifacts/:artifactId/content",
        async ({ request }) => {
          requestedProfiles.push(
            new URL(request.url).searchParams.get("manifest_profile_sha256"),
          );
          await pendingRead;
          return HttpResponse.json(
            {
              status: 403,
              status_code: 403,
              detail:
                "The selected artifact is outside the current access scope",
              code: "artifact_tenant_mismatch",
            },
            { status: 403 },
          );
        },
      ),
    );

    try {
      await act(async () => {
        await queryClient.refetchQueries({ queryKey: queryKeys.authMe() });
      });
      await waitFor(() =>
        expect(requestedProfiles).toEqual([historical.manifest_profile_sha256]),
      );
      expect(screen.getByTestId("artifact-page")).toBeVisible();
      expect(screen.queryByText(/"rows": 120/)).not.toBeInTheDocument();
    } finally {
      finishRead();
    }

    expect(
      await screen.findByText("This request needs different access."),
    ).toBeVisible();
    expect(screen.queryByText(/"rows": 120/)).not.toBeInTheDocument();
    const scopedReads = queryClient.getQueriesData({ queryKey: contentPrefix });
    expect(scopedReads).toHaveLength(2);
    expect(scopedReads).toContainEqual(priorReads[0]);
  });

  it("shows missing input and incomplete lineage for the requested profile", async () => {
    const { requests } = installEditionReaders();
    const user = userEvent.setup();
    mountEditionReader();
    await expectEdition(historical);

    const page = within(screen.getByTestId("artifact-page"));
    await user.click(page.getByRole("button", { name: "Lineage" }));
    expect(
      await page.findByText("Missing artifacts: " + missingInputId),
    ).toBeVisible();
    expect(page.getByText("Complete")).toBeVisible();
    expect(page.getByText("No")).toBeVisible();
    expect(screen.getByTestId("artifact-resolved-profile")).toHaveTextContent(
      historical.manifest_profile_sha256,
    );
    expect(requests.at(-1)).toEqual({
      leaf: "lineage",
      profile: historical.manifest_profile_sha256,
    });
  });
});
