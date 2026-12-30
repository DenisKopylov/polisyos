import { Link, Route, Routes, useLocation } from "react-router-dom";
import { act, renderHook, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { useEffect } from "react";

import { clearAuthSession, setAuthAccessToken } from "@/app/auth/authSession";
import { useAuthz } from "@/app/authz/AuthzProvider";
import {
  RuntimeApiProvider,
  useRuntimeApiIncident,
} from "@/app/providers/RuntimeApiProvider";
import { emitRuntimeApiEvent } from "@/api/runtimeApiEvents";
import * as loginNavigation from "@/features/auth";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { renderWithProviders } from "@/test/render";

beforeEach(() => setAuthAccessToken(null));
afterEach(() => setAuthAccessToken(null));

function RuntimeIncidentProbe({ onMount }: { onMount?: () => void }) {
  const { incident, dismissIncident } = useRuntimeApiIncident();
  const location = useLocation();
  const { decision } = useAuthz();

  useEffect(() => {
    onMount?.();
  }, [onMount]);

  return (
    <div>
      {decision.kind === "verified" ? (
        <span data-testid="runtime-incident-auth-ready" />
      ) : null}
      <span data-testid="location">{`${location.pathname}${location.search}`}</span>
      <span data-testid="incident">
        {incident ? `${incident.status}:${incident.code}` : "none"}
      </span>
      <Link to="/platform">platform</Link>
      <button type="button" onClick={dismissIncident}>
        dismiss
      </button>
    </div>
  );
}

describe("RuntimeApiProvider", () => {
  it("surfaces dismissible incidents for 5xx responses", async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <RuntimeApiProvider>
        <RuntimeIncidentProbe />
      </RuntimeApiProvider>,
      {
        initialEntries: ["/runs"],
      },
    );

    act(() => {
      emitRuntimeApiEvent({
        code: "runtime_failed",
        detail: "backend unavailable",
        requestId: "req-1",
        source: "runtime",
        status: 500,
        timestamp: Date.now(),
      });
    });

    await waitFor(() =>
      expect(screen.getByTestId("incident")).toHaveTextContent(
        "500:runtime_failed",
      ),
    );

    await user.click(screen.getByRole("button", { name: "dismiss" }));
    await waitFor(() =>
      expect(screen.getByTestId("incident")).toHaveTextContent("none"),
    );
  });

  it("keeps a direct 401 reason distinct and clears a stale incident", async () => {
    renderWithProviders(
      <RuntimeApiProvider>
        <RuntimeIncidentProbe />
      </RuntimeApiProvider>,
      {
        initialEntries: ["/runs?status=running"],
      },
    );

    act(() => {
      emitRuntimeApiEvent({
        code: "runtime_unavailable",
        detail: "backend unavailable",
        requestId: "req-before-401",
        source: "runtime",
        status: 503,
        timestamp: Date.now(),
      });
    });
    await waitFor(() =>
      expect(screen.getByTestId("incident")).toHaveTextContent(
        "503:runtime_unavailable",
      ),
    );

    act(() => {
      emitRuntimeApiEvent({
        code: "unauthorized",
        detail: "token expired",
        requestId: "req-2",
        source: "runtime",
        status: 401,
        timestamp: Date.now(),
      });
    });

    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/login?next=%2Fruns%3Fstatus%3Drunning&reason=runtime_unauthorized",
      ),
    );
    expect(screen.getByTestId("incident")).toHaveTextContent("none");
  });

  it("redirects a failed auth refresh with its own reason and clears stale incidents", async () => {
    renderWithProviders(
      <RuntimeApiProvider>
        <RuntimeIncidentProbe />
      </RuntimeApiProvider>,
      {
        initialEntries: ["/runs?status=running"],
      },
    );
    await screen.findByTestId("runtime-incident-auth-ready");

    act(() => {
      emitRuntimeApiEvent({
        code: "runtime_unavailable",
        detail: "backend unavailable",
        requestId: "req-before-refresh-failure",
        source: "runtime",
        status: 503,
        timestamp: Date.now(),
      });
    });
    await waitFor(() =>
      expect(screen.getByTestId("incident")).toHaveTextContent(
        "503:runtime_unavailable",
      ),
    );

    act(() => clearAuthSession("refresh_failed:401"));

    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/login?next=%2Fruns%3Fstatus%3Drunning&reason=auth_refresh_failed",
      ),
    );
    expect(screen.getByTestId("incident")).toHaveTextContent("none");
  });

  it("preserves the requested workspace while sign-in is already open", async () => {
    const signInPath = "/login?next=%2Fcompose%3Fmode%3Dnl";
    renderWithProviders(
      <RuntimeApiProvider>
        <RuntimeIncidentProbe />
      </RuntimeApiProvider>,
      { initialEntries: [signInPath] },
    );
    await screen.findByTestId("runtime-incident-auth-ready");

    const resolveLogin = vi
      .spyOn(loginNavigation, "buildLoginNavigationTarget")
      .mockReturnValue({
        href: "/identity/sign-in?next=%2Flogin",
        mode: "document",
        usesDedicatedLogin: true,
      });
    try {
      act(() => {
        emitRuntimeApiEvent({
          code: "unauthorized",
          detail: "session unavailable",
          requestId: "req-sign-in",
          source: "runtime",
          status: 401,
          timestamp: Date.now(),
        });
      });

      expect(resolveLogin).not.toHaveBeenCalled();
      expect(screen.getByTestId("location")).toHaveTextContent(signInPath);
    } finally {
      resolveLogin.mockRestore();
    }
  });

  it("dedupes repeated incidents within the cooldown window", async () => {
    const user = userEvent.setup();
    const mounted = vi.fn();
    const authRequested = vi.fn();
    let finishAuthRead!: () => void;
    const currentAuth = new Promise<void>((resolve) => {
      finishAuthRead = resolve;
    });
    server.use(
      http.get("*/api/v1/auth/me", async () => {
        authRequested();
        await currentAuth;
        return HttpResponse.json(TEST_AUTH_ME_RESPONSE);
      }),
    );
    renderWithProviders(
      <RuntimeApiProvider>
        <RuntimeIncidentProbe onMount={mounted} />
      </RuntimeApiProvider>,
      {
        initialEntries: ["/runs"],
      },
    );

    const startupIncident = screen.getByTestId("incident");
    try {
      await waitFor(() => expect(authRequested).toHaveBeenCalled());
      expect(mounted).toHaveBeenCalledTimes(1);
      expect(
        screen.queryByTestId("runtime-incident-auth-ready"),
      ).not.toBeInTheDocument();
      act(() => {
        emitRuntimeApiEvent({
          code: "runtime_failed",
          detail: "backend unavailable",
          requestId: "req-startup",
          source: "runtime",
          status: 500,
          timestamp: 500,
        });
      });
      expect(startupIncident).toHaveTextContent("500:runtime_failed");
    } finally {
      finishAuthRead();
    }
    await screen.findByTestId("runtime-incident-auth-ready");
    expect(startupIncident).not.toBeInTheDocument();
    expect(mounted).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("incident")).toHaveTextContent("none");

    act(() => {
      emitRuntimeApiEvent({
        code: "runtime_failed",
        detail: "backend unavailable",
        requestId: "req-1",
        source: "runtime",
        status: 500,
        timestamp: 1_000,
      });
    });

    await waitFor(() =>
      expect(screen.getByTestId("incident")).toHaveTextContent(
        "500:runtime_failed",
      ),
    );

    await user.click(screen.getByRole("button", { name: "dismiss" }));
    await waitFor(() =>
      expect(screen.getByTestId("incident")).toHaveTextContent("none"),
    );

    act(() => {
      emitRuntimeApiEvent({
        code: "runtime_failed",
        detail: "backend unavailable",
        requestId: "req-2",
        source: "runtime",
        status: 500,
        timestamp: 2_000,
      });
    });

    await waitFor(() =>
      expect(screen.getByTestId("incident")).toHaveTextContent("none"),
    );

    act(() => {
      emitRuntimeApiEvent({
        code: "runtime_failed",
        detail: "backend unavailable",
        requestId: "req-3",
        source: "runtime",
        status: 500,
        timestamp: 7_000,
      });
    });

    await waitFor(() =>
      expect(screen.getByTestId("incident")).toHaveTextContent(
        "500:runtime_failed",
      ),
    );
    expect(mounted).toHaveBeenCalledTimes(2);
  });

  it("clears dismissible incidents when the pathname changes", async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <RuntimeApiProvider>
        <Routes>
          <Route path="/runs" element={<RuntimeIncidentProbe />} />
          <Route path="/platform" element={<RuntimeIncidentProbe />} />
        </Routes>
      </RuntimeApiProvider>,
      {
        initialEntries: ["/runs"],
      },
    );

    await screen.findByTestId("runtime-incident-auth-ready");
    act(() => {
      emitRuntimeApiEvent({
        code: "forbidden",
        detail: "access denied",
        requestId: "req-4",
        source: "runtime",
        status: 403,
        timestamp: Date.now(),
      });
    });

    await waitFor(() =>
      expect(screen.getByTestId("incident")).toHaveTextContent("403:forbidden"),
    );

    const link = screen.getByRole("link", { name: "platform" });
    const clicks: MouseEvent[] = [];
    link.addEventListener("click", (event) => clicks.push(event), {
      once: true,
    });
    expect(link).toBeInTheDocument();
    await user.click(link);
    expect(clicks).toHaveLength(1);
    expect(clicks[0]?.defaultPrevented).toBe(true);

    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent("/platform"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("incident")).toHaveTextContent("none"),
    );
  });

  it("does not redirect again when unauthorized happens on the login route", async () => {
    renderWithProviders(
      <RuntimeApiProvider>
        <RuntimeIncidentProbe />
      </RuntimeApiProvider>,
      {
        initialEntries: ["/login"],
      },
    );

    act(() => {
      emitRuntimeApiEvent({
        code: "unauthorized",
        detail: "token expired",
        requestId: "req-5",
        source: "runtime",
        status: 401,
        timestamp: Date.now(),
      });
    });

    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent("/login"),
    );
    expect(screen.getByTestId("incident")).toHaveTextContent("none");
  });

  it("requires useRuntimeApiIncident to be used inside the provider", () => {
    expect(() => renderHook(() => useRuntimeApiIncident())).toThrow(
      "useRuntimeApiIncident must be used within a RuntimeApiProvider",
    );
  });
});
