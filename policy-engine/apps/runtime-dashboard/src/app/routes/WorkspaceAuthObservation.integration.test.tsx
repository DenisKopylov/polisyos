import { onlineManager } from "@tanstack/react-query";
import { act, screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { useLocation } from "react-router-dom";
import {
  afterAll,
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  onTestFinished,
  vi,
} from "vitest";

import { queryKeys } from "@/api/queryKeys";
import { setAuthAccessToken } from "@/app/auth/authSession";
import { RuntimeApiProvider } from "@/app/providers/RuntimeApiProvider";
import en from "@/shared/i18n/locales/en.json";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { renderRouteWithProviders } from "@/test/routes";

import { WorkspaceBoundary } from "./WorkspaceBoundary";

vi.hoisted(() => {
  vi.stubEnv("VITE_RUNTIME_API_URL", "http://localhost");
  vi.stubEnv("VITE_AUTH_REFRESH_URL", "");
  vi.stubEnv("VITE_LOGIN_URL", "/login");
});
afterAll(() => vi.unstubAllEnvs());
beforeEach(() => {
  setAuthAccessToken(null);
});
afterEach(() => {
  onlineManager.setOnline(true);
});

function SignInDestination() {
  const { search } = useLocation();
  return <output>{new URLSearchParams(search).get("next")}</output>;
}

function mountWorkspace(reply: () => Response | Promise<Response>) {
  let authRequests = 0;
  server.use(
    http.get("*/api/v1/auth/me", () => {
      authRequests += 1;
      return reply();
    }),
  );

  const view = renderRouteWithProviders({
    path: "/compose",
    element: (
      <RuntimeApiProvider>
        <WorkspaceBoundary workspaceKey="scenarioComposer">
          <button type="button">Protected Composer action</button>
        </WorkspaceBoundary>
      </RuntimeApiProvider>
    ),
    extraRoutes: [{ path: "/login", element: <SignInDestination /> }],
  });

  return { ...view, authRequests: () => authRequests };
}

function expectProtectedChildClosed() {
  expect(
    screen.queryByRole("button", { name: "Protected Composer action" }),
  ).not.toBeInTheDocument();
}

async function expectUnverifiedAccess() {
  const { workspaceAccessChecking, workspaceAccessUnverified } =
    en.shell.header;
  const notice = await screen.findByText(
    (text) =>
      text === workspaceAccessChecking || text === workspaceAccessUnverified,
  );
  expect.soft(notice).toHaveTextContent(workspaceAccessUnverified);
}

describe("WorkspaceBoundary with live auth observations", () => {
  it("distinguishes offline queued verification from a request in progress", async () => {
    onlineManager.setOnline(false);
    let releaseAuth!: () => void;
    const pendingAuth = new Promise<void>((resolve) => {
      releaseAuth = resolve;
    });
    onTestFinished(releaseAuth);
    const { authRequests, queryClient } = mountWorkspace(async () => {
      await pendingAuth;
      return HttpResponse.json(TEST_AUTH_ME_RESPONSE);
    });

    await waitFor(() =>
      expect(queryClient.getQueryState(queryKeys.authMe())?.fetchStatus).toBe(
        "paused",
      ),
    );
    expect(authRequests()).toBe(0);
    await expectUnverifiedAccess();
    expectProtectedChildClosed();

    act(() => onlineManager.setOnline(true));
    await waitFor(() => expect(authRequests()).toBe(1));
    expect(
      await screen.findByText(en.shell.header.workspaceAccessChecking),
    ).toBeVisible();
    expect(queryClient.getQueryState(queryKeys.authMe())?.fetchStatus).toBe(
      "fetching",
    );
    expectProtectedChildClosed();

    releaseAuth();
    const protectedChild = await screen.findByRole("button", {
      name: "Protected Composer action",
    });
    expect(protectedChild).toBeVisible();
    expect(authRequests()).toBe(1);

    act(() => onlineManager.setOnline(false));
    expect(queryClient.getQueryState(queryKeys.authMe())?.fetchStatus).toBe(
      "idle",
    );
    expect(protectedChild).toBeVisible();
    expect(authRequests()).toBe(1);

    act(() => {
      void queryClient.invalidateQueries({
        exact: true,
        queryKey: queryKeys.authMe(),
      });
    });
    await waitFor(() =>
      expect(queryClient.getQueryState(queryKeys.authMe())?.fetchStatus).toBe(
        "paused",
      ),
    );
    await expectUnverifiedAccess();
    expectProtectedChildClosed();
    expect(authRequests()).toBe(1);

    act(() => onlineManager.setOnline(true));
    expect(
      await screen.findByRole("button", { name: "Protected Composer action" }),
    ).toBeVisible();
    expect(authRequests()).toBe(2);
  });

  it.each([
    [408, en.shell.header.workspaceAccessUnverified],
    [403, en.shell.header.workspaceAccessCheckRejected],
  ] as const)(
    "keeps the child closed after HTTP %s",
    async (status: number, expected: string) => {
      const { authRequests } = mountWorkspace(() =>
        HttpResponse.json(
          { status, detail: "Fixture auth response" },
          { status },
        ),
      );

      expect(await screen.findByText(expected)).toBeVisible();
      expect(authRequests()).toBe(1);
      expect(
        screen.queryByText(en.shell.header.workspaceAccessDenied),
      ).not.toBeInTheDocument();
      expectProtectedChildClosed();
    },
  );

  it("routes a genuine 401 to signin with the requested workspace", async () => {
    const { authRequests } = mountWorkspace(() =>
      HttpResponse.json(
        { status: 401, detail: "Fixture auth response" },
        { status: 401 },
      ),
    );

    expect(await screen.findByText("/compose")).toBeVisible();
    expect(authRequests()).toBe(1);
    expect(
      screen.queryByText(en.shell.header.workspaceAccessDenied),
    ).not.toBeInTheDocument();
    expectProtectedChildClosed();
  });

  it("shows a role denial after a fresh verified viewer response", async () => {
    const { authRequests } = mountWorkspace(() =>
      HttpResponse.json({
        ...TEST_AUTH_ME_RESPONSE,
        permissions: ["runs.view"],
        roles: ["viewer"],
      }),
    );

    expect(
      await screen.findByText(en.shell.header.workspaceAccessDenied),
    ).toBeVisible();
    expect(authRequests()).toBe(1);
    expectProtectedChildClosed();
  });
});
