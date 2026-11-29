import { runInNewContext } from "node:vm";

import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Link, MemoryRouter, Route, Routes } from "react-router-dom";

import dashboardHtml from "../../../index.html?raw";
import {
  PRODUCT_FAVICON_HREF,
  PUBLIC_FAVICON_HREF,
  resolveBrandSurface,
  resolveFaviconHref,
  RouteIconProvider,
} from "./RouteIconProvider";

const startupScript =
  dashboardHtml.match(/<script>\s*([\s\S]*?)<\/script>/)?.[1] ?? "";

if (!startupScript) {
  throw new Error("Runtime dashboard startup script is missing.");
}

function currentFaviconHref() {
  return document
    .querySelector<HTMLLinkElement>('link[rel="icon"]')
    ?.getAttribute("href");
}

function startupFaviconHref(pathname: string) {
  document.head.innerHTML =
    '<meta name="theme-color" content="#fbf8f2" /><link id="app-favicon" rel="icon" type="image/svg+xml" href="/atlas/logo-mark.svg" />';
  runInNewContext(startupScript, {
    document,
    window: {
      location: { pathname },
      localStorage: { getItem: () => null },
    },
  });
  return currentFaviconHref();
}

describe("RouteIconProvider", () => {
  beforeEach(() => {
    document.head.innerHTML =
      '<link id="app-favicon" rel="icon" type="image/svg+xml" href="/atlas/logo-mark.svg" />';
  });

  it("resolves public and product surfaces by pathname", () => {
    expect(resolveBrandSurface("/welcome")).toBe("public");
    expect(resolveBrandSurface("/login")).toBe("public");
    expect(resolveBrandSurface("/public/decisions")).toBe("public");
    expect(resolveBrandSurface("/public/decisions/example")).toBe("public");
    expect(resolveBrandSurface("/public/decisions-archive")).toBe("product");
    expect(resolveBrandSurface("/runs/run-1/overview")).toBe("product");
    expect(resolveFaviconHref("/welcome")).toBe(PUBLIC_FAVICON_HREF);
    expect(resolveFaviconHref("/runs")).toBe(PRODUCT_FAVICON_HREF);
  });

  it("keeps the cold-start favicon aligned with the route provider", () => {
    for (const pathname of [
      "/login",
      "/welcome",
      "/runs/example",
      "/public/decisions",
      "/public/decisions/example",
      "/public/decisions-archive",
    ]) {
      const startupHref = startupFaviconHref(pathname);
      const mounted = render(
        <MemoryRouter initialEntries={[pathname]}>
          <RouteIconProvider />
        </MemoryRouter>,
      );

      expect({ pathname, href: startupHref }).toEqual({
        pathname,
        href: currentFaviconHref(),
      });
      mounted.unmount();
    }
  });

  it("switches favicon when route changes", async () => {
    const user = userEvent.setup();

    render(
      <MemoryRouter initialEntries={["/welcome"]}>
        <RouteIconProvider />
        <Routes>
          <Route
            path="/welcome"
            element={<Link to="/runs">Open product</Link>}
          />
          <Route path="/runs" element={<Link to="/welcome">Back home</Link>} />
        </Routes>
      </MemoryRouter>,
    );

    expect(currentFaviconHref()).toBe(PUBLIC_FAVICON_HREF);

    await user.click(screen.getByRole("link", { name: "Open product" }));
    expect(currentFaviconHref()).toBe(PRODUCT_FAVICON_HREF);
  });
});
