import {
  createServer,
  type IncomingMessage,
  type Server,
  type ServerResponse,
} from "node:http";

import type { Page } from "@playwright/test";

type Waiter = () => void;

/** A small real HTTP/SSE endpoint for browser-native Clerk stream journeys. */
export class ClerkSseFixture {
  private readonly server: Server;
  private readonly connections = new Map<string, Set<ServerResponse>>();
  private readonly connectedRunIds = new Set<string>();
  private readonly waiters = new Map<string, Set<Waiter>>();
  private readonly dashboardOrigin: string;
  private port: number | null = null;

  constructor(dashboardOrigin = "http://127.0.0.1:5173") {
    this.dashboardOrigin = dashboardOrigin;
    this.server = createServer((request, response) => {
      this.handleRequest(request, response);
    });
  }

  async start(): Promise<void> {
    await new Promise<void>((resolve, reject) => {
      this.server.once("error", reject);
      this.server.listen(0, "127.0.0.1", resolve);
    });
    const address = this.server.address();
    if (!address || typeof address === "string") {
      throw new Error("Clerk SSE fixture did not bind a TCP port.");
    }
    this.port = address.port;
  }

  async routeEventSources(page: Page): Promise<void> {
    await page.route("**/api/v1/runs/*/live", async (route) => {
      const requestUrl = new URL(route.request().url());
      const runPath = /^\/api\/v1\/runs\/[^/]+\/live$/.test(
        requestUrl.pathname,
      );
      if (!runPath || route.request().method() !== "GET") {
        await route.continue();
        return;
      }
      if (this.port === null) {
        throw new Error("Clerk SSE fixture must start before route setup.");
      }
      requestUrl.port = String(this.port);
      await route.continue({ url: requestUrl.toString() });
    });
  }

  async waitForConnection(runId: string, timeoutMs = 5_000): Promise<void> {
    await this.waitFor(
      runId,
      () => (this.connections.get(runId)?.size ?? 0) > 0,
      `native EventSource connection for ${runId}`,
      timeoutMs,
    );
  }

  async waitForDisconnect(runId: string, timeoutMs = 5_000): Promise<void> {
    if (!this.connectedRunIds.has(runId)) {
      throw new Error(
        `No native EventSource connection was observed for ${runId}.`,
      );
    }
    await this.waitFor(
      runId,
      () => (this.connections.get(runId)?.size ?? 0) === 0,
      `native EventSource disconnect for ${runId}`,
      timeoutMs,
    );
  }

  activeConnections(runId: string): number {
    return this.connections.get(runId)?.size ?? 0;
  }

  sendSnapshot(runId: string, payload: unknown): number {
    const frame = `event: snapshot\ndata: ${JSON.stringify(payload)}\n\n`;
    let sent = 0;
    for (const response of this.connections.get(runId) ?? []) {
      if (response.destroyed || response.writableEnded) continue;
      response.write(frame);
      sent += 1;
    }
    return sent;
  }

  async close(): Promise<void> {
    for (const responses of this.connections.values()) {
      for (const response of responses) response.end();
    }
    if (!this.server.listening) return;
    await new Promise<void>((resolve, reject) => {
      this.server.close((error) => (error ? reject(error) : resolve()));
    });
    this.port = null;
  }

  private handleRequest(
    request: IncomingMessage,
    response: ServerResponse,
  ): void {
    const origin = request.headers.origin;
    const allowedOrigin = !origin || origin === this.dashboardOrigin;
    if (allowedOrigin) {
      response.setHeader("Access-Control-Allow-Origin", this.dashboardOrigin);
      response.setHeader("Access-Control-Allow-Credentials", "true");
      response.setHeader("Vary", "Origin");
    }
    if (request.method === "OPTIONS") {
      response.setHeader("Access-Control-Allow-Methods", "GET, OPTIONS");
      response.writeHead(allowedOrigin ? 204 : 403).end();
      return;
    }
    if (!allowedOrigin) {
      response.writeHead(403).end();
      return;
    }
    const pathname = new URL(request.url ?? "/", this.dashboardOrigin).pathname;
    const match = /^\/api\/v1\/runs\/([^/]+)\/live$/.exec(pathname);
    if (request.method !== "GET" || !match) {
      response.writeHead(404).end();
      return;
    }
    const runId = decodeURIComponent(match[1] ?? "");
    response.writeHead(200, {
      "Cache-Control": "no-cache, no-transform",
      Connection: "keep-alive",
      "Content-Type": "text/event-stream; charset=utf-8",
      "X-Accel-Buffering": "no",
    });
    response.flushHeaders();
    response.write(": connected\n\n");

    const active = this.connections.get(runId) ?? new Set<ServerResponse>();
    active.add(response);
    this.connections.set(runId, active);
    this.connectedRunIds.add(runId);
    this.signal(runId);

    let detached = false;
    response.once("close", () => {
      if (detached) return;
      detached = true;
      active.delete(response);
      if (active.size === 0) this.connections.delete(runId);
      this.signal(runId);
    });
  }

  private async waitFor(
    runId: string,
    predicate: () => boolean,
    description: string,
    timeoutMs: number,
  ): Promise<void> {
    if (predicate()) return;
    await new Promise<void>((resolve, reject) => {
      const check: Waiter = () => {
        if (!predicate()) return;
        cleanup();
        resolve();
      };
      const cleanup = () => {
        clearTimeout(timer);
        const runWaiters = this.waiters.get(runId);
        runWaiters?.delete(check);
        if (runWaiters?.size === 0) this.waiters.delete(runId);
      };
      const timer = setTimeout(() => {
        cleanup();
        reject(new Error(`Timed out waiting for ${description}.`));
      }, timeoutMs);
      const runWaiters = this.waiters.get(runId) ?? new Set<Waiter>();
      runWaiters.add(check);
      this.waiters.set(runId, runWaiters);
    });
  }

  private signal(runId: string): void {
    for (const waiter of this.waiters.get(runId) ?? []) waiter();
  }
}
