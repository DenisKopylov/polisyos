import { act, fireEvent, render, screen } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { http, HttpResponse } from "msw";

import { useSuspenseRunEvidenceContext } from "@/api/hooks/useRunEvidenceContext";
import { queryKeys } from "@/api/queryKeys";
import { FeatureAsyncBoundary } from "@/shared/components/FeatureAsyncBoundary";
import { server } from "@/test/msw/server";
import { createAppRenderHarness } from "@/test/render";

vi.hoisted(() => {
  vi.stubEnv("VITE_RUNTIME_API_URL", "http://localhost");
});
afterAll(() => vi.unstubAllEnvs());

function EvidenceProbe() {
  const query = useSuspenseRunEvidenceContext("core-a");
  return <p>{query.data.context.warnings?.[0]}</p>;
}

it("withdraws a successful Suspense read on a wrong-run refresh and recovers on retry", async () => {
  let reads = 0;
  server.use(
    http.get("*/api/v1/runs/core-a/evidence-context", () => {
      reads += 1;
      return HttpResponse.json({
        meta: {
          generated_at: "2026-03-09T10:00:00Z",
          request_id: "evidence-refresh",
          source_kinds: ["core_run"],
        },
        context: {
          run_id: reads === 2 ? "core-b" : "core-a",
          source_kind: "core_run",
          warnings: [`observation-${reads}`],
        },
      });
    }),
  );
  const { queryClient, baseWrapper: Providers } = createAppRenderHarness();
  const router = createMemoryRouter([
    {
      path: "/",
      element: (
        <Providers>
          <FeatureAsyncBoundary
            feature="evidence"
            title="Read refused"
            body="Retry this run"
            loading="loading"
          >
            <EvidenceProbe />
          </FeatureAsyncBoundary>
        </Providers>
      ),
    },
  ]);
  render(<RouterProvider router={router} />);
  const key = queryKeys.runEvidenceContext("core-a");
  expect(await screen.findByText("observation-1")).toBeInTheDocument();
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: key, exact: true });
  });
  expect(await screen.findByText("Read refused")).toBeInTheDocument();
  expect(queryClient.getQueryData(key)).toBeUndefined();
  expect(screen.queryByText("observation-1")).not.toBeInTheDocument();
  expect(screen.queryByText("observation-2")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: /retry/i }));
  expect(await screen.findByText("observation-3")).toBeInTheDocument();
  expect(reads).toBe(3);
  router.dispose();
});
