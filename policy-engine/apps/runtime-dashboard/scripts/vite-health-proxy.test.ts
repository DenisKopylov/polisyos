// @vitest-environment node

import type { IncomingMessage } from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { loadConfigFromFile } from "vite";
import { describe, expect, it } from "vitest";

const dashboardRoot = fileURLToPath(new URL("..", import.meta.url));

async function loadHealthProxy() {
  const loaded = await loadConfigFromFile(
    { command: "serve", mode: "test" },
    path.join(dashboardRoot, "vite.config.ts"),
    dashboardRoot,
  );
  const proxy = loaded?.config.server?.proxy;
  if (!proxy || Array.isArray(proxy)) {
    throw new Error("Vite dashboard proxy rules are unavailable");
  }

  const health = proxy["/health"];
  if (!health || typeof health === "string" || !health.bypass) {
    throw new Error("Vite /health proxy bypass is unavailable");
  }

  return { api: proxy["/api/v1"], health, ready: proxy["/ready"] };
}

function request(method: string, url: string, accept: string): IncomingMessage {
  return { method, url, headers: { accept } } as IncomingMessage;
}

describe("dashboard Vite health proxy", () => {
  it("routes only exact HTML GET navigation to the SPA and preserves probes", async () => {
    const proxies = await loadHealthProxy();
    const bypass = proxies.health.bypass;
    if (!bypass) {
      throw new Error("Vite /health proxy bypass is unavailable");
    }

    expect(
      bypass(
        request(
          "GET",
          "/health?from=dashboard",
          "text/html,application/xhtml+xml",
        ),
        undefined,
        proxies.health,
      ),
    ).toBe("/index.html");
    expect(
      bypass(
        request("GET", "/health", "application/json"),
        undefined,
        proxies.health,
      ),
    ).toBeUndefined();
    expect(
      bypass(
        request("HEAD", "/health", "text/html"),
        undefined,
        proxies.health,
      ),
    ).toBeUndefined();
    expect(
      bypass(
        request("GET", "/health/details", "text/html"),
        undefined,
        proxies.health,
      ),
    ).toBeUndefined();
    expect(proxies.ready).toBeTruthy();
    expect(proxies.api).toBeTruthy();
  });
});
