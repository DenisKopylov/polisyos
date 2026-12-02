import { expect, test } from "@playwright/test";

import { installDashboardTestState } from "../helpers/runtime-dashboard";

const TYPOGRAPHY_SAMPLE = "0123456789 '− ІіЇїЄєҐґ ₴";
const REQUIRED_FONT_ASSETS = [
  "manrope-latin-400-normal",
  "manrope-cyrillic-400-normal",
  "manrope-cyrillic-ext-400-normal",
  "ibm-plex-mono-latin-500-normal",
  "ibm-plex-mono-cyrillic-500-normal",
  "ibm-plex-mono-cyrillic-ext-500-normal",
] as const;

test("loads the bundled font subsets used by Ukrainian typography tokens", async ({
  page,
}) => {
  const fontResponses = new Map<string, number>();
  page.on("response", (response) => {
    const pathname = new URL(response.url()).pathname;
    if (pathname.endsWith(".woff2")) {
      fontResponses.set(pathname, response.status());
    }
  });

  await installDashboardTestState(page, { theme: "light" });
  await page.goto("/welcome");
  await expect(page.locator("#root")).toBeAttached();

  await page.evaluate(async (text) => {
    const specimen = document.createElement("section");
    specimen.lang = "uk";
    specimen.dataset.testid = "ux12-font-glyph-sample";
    specimen.style.cssText =
      "position:fixed;inset:auto auto 1rem 1rem;z-index:9999;background:var(--paper);color:var(--ink);padding:1rem";

    const sans = document.createElement("p");
    sans.className = "font-sans";
    sans.style.fontWeight = "400";
    sans.textContent = text;

    const mono = document.createElement("p");
    mono.className = "font-mono";
    mono.style.fontWeight = "500";
    mono.textContent = text;

    specimen.append(sans, mono);
    document.body.append(specimen);

    await Promise.all([
      document.fonts.load('400 16px "Manrope"', text),
      document.fonts.load('500 14px "IBM Plex Mono"', text),
    ]);
    await document.fonts.ready;
  }, TYPOGRAPHY_SAMPLE);

  const specimen = page.getByTestId("ux12-font-glyph-sample");
  await expect(specimen).toBeVisible();
  await expect(specimen).toContainText(TYPOGRAPHY_SAMPLE);
  const renderedFamilies = await specimen
    .locator("p")
    .evaluateAll((elements) =>
      elements.map((element) => getComputedStyle(element).fontFamily),
    );
  expect(renderedFamilies[0]).toContain("Manrope");
  expect(renderedFamilies[1]).toContain("IBM Plex Mono");

  const loadedAssets = () =>
    REQUIRED_FONT_ASSETS.filter((asset) =>
      [...fontResponses.keys()].some((pathname) => pathname.includes(asset)),
    );
  await expect
    .poll(loadedAssets, { timeout: 10_000 })
    .toHaveLength(REQUIRED_FONT_ASSETS.length);

  for (const asset of REQUIRED_FONT_ASSETS) {
    const response = [...fontResponses.entries()].find(([pathname]) =>
      pathname.includes(asset),
    );
    expect(
      response,
      `${asset} must be requested by the rendered specimen`,
    ).toBeDefined();
    expect(response?.[1], `${asset} must load successfully`).toBe(200);
  }
});
