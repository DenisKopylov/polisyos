import { expect, test, type Locator, type Page } from "@playwright/test";

import {
  applyRuntimeApiScenario,
  clearRuntimeApiScenarios,
  installDashboardTestState,
  readFixtureMetadata,
  waitForDashboardSurface,
} from "../helpers/runtime-dashboard";

const TYPOGRAPHY_SAMPLE = "0123456789 'ʼ− ІіЇїЄєҐґ ₴";
const FONT_SAMPLE_TEST_ID = "ux12-font-glyph-sample";
const REQUIRED_FONT_ASSETS = [
  "manrope-latin-400-normal",
  "manrope-cyrillic-400-normal",
  "ibm-plex-mono-latin-500-normal",
  "ibm-plex-mono-cyrillic-500-normal",
  "ibm-plex-mono-cyrillic-ext-500-normal",
] as const;
const MANROPE_CYRILLIC_EXT = "manrope-cyrillic-ext-400-normal";
const THEMES = [
  { theme: "light", contrast: "no-preference", forcedColors: "none" },
  { theme: "dark", contrast: "no-preference", forcedColors: "none" },
  { theme: "light", contrast: "more", forcedColors: "none" },
  { theme: "dark", contrast: "no-preference", forcedColors: "active" },
] as const;

test.use({ locale: "uk-UA", reducedMotion: "reduce" });

async function renderTypographySample(page: Page) {
  await page.evaluate(
    async ({ testId, text }) => {
      const specimen = document.createElement("section");
      specimen.lang = "uk";
      specimen.dataset.testid = testId;
      specimen.style.cssText =
        "position:fixed;inset:auto auto 1rem 1rem;z-index:9999;background:var(--paper);color:var(--ink);padding:1rem";

      for (const [family, weight] of [
        ["sans", "400"],
        ["mono", "500"],
      ]) {
        const line = document.createElement("p");
        line.className = `font-${family}`;
        line.style.fontWeight = weight;
        for (const character of text) {
          const glyph = document.createElement("span");
          glyph.dataset.glyph = character;
          glyph.textContent = character;
          line.append(glyph);
        }
        specimen.append(line);
      }
      document.body.append(specimen);
      await Promise.allSettled([
        document.fonts.load('400 16px "Manrope"', text),
        document.fonts.load('500 14px "IBM Plex Mono"', text),
      ]);
      await document.fonts.ready;
    },
    { testId: FONT_SAMPLE_TEST_ID, text: TYPOGRAPHY_SAMPLE },
  );
  const specimen = page.getByTestId(FONT_SAMPLE_TEST_ID);
  await expect(specimen).toBeVisible();
  await expect(specimen).toContainText(TYPOGRAPHY_SAMPLE);
  return specimen;
}

async function renderedGlyphFonts(page: Page) {
  const session = await page.context().newCDPSession(page);
  await session.send("DOM.enable");
  await session.send("CSS.enable");
  try {
    const { root } = await session.send("DOM.getDocument");
    const fonts = [];
    for (const family of ["sans", "mono"]) {
      for (const glyph of TYPOGRAPHY_SAMPLE.replaceAll(" ", "")) {
        const { nodeId } = await session.send("DOM.querySelector", {
          nodeId: root.nodeId,
          selector: `[data-testid="${FONT_SAMPLE_TEST_ID}"] .font-${family} [data-glyph="${glyph}"]`,
        });
        const { fonts: usedFonts } = await session.send(
          "CSS.getPlatformFontsForNode",
          { nodeId },
        );
        fonts.push({ family, glyph, usedFonts });
      }
    }
    return fonts;
  } finally {
    await session.detach();
  }
}

test("loads the bundled font subsets used by Ukrainian typography tokens", async ({
  page,
}, testInfo) => {
  const fontResponses = new Map<string, number>();
  page.on("response", (response) => {
    const pathname = new URL(response.url()).pathname;
    if (pathname.endsWith(".woff2")) {
      fontResponses.set(pathname, response.status());
    }
  });

  await installDashboardTestState(page, { theme: "light" });
  await page.goto("/welcome");
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  const specimen = await renderTypographySample(page);
  const renderedFamilies = await specimen
    .locator("p")
    .evaluateAll((elements) =>
      elements.map((element) => getComputedStyle(element).fontFamily),
    );
  expect(renderedFamilies[0]).toContain("Manrope");
  expect(renderedFamilies[1]).toContain("IBM Plex Mono");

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
  const manropeExtendedResponse = [...fontResponses.entries()].find(
    ([pathname]) => pathname.includes(MANROPE_CYRILLIC_EXT),
  );
  if (manropeExtendedResponse) {
    expect(manropeExtendedResponse[1]).toBe(200);
  } else {
    // The production build inlines this small Cyrillic-ext font.
    const inlineExtendedFace = await page.evaluate(() =>
      [...document.styleSheets].some((sheet) =>
        [...sheet.cssRules].some((rule) => {
          if (!(rule instanceof CSSFontFaceRule)) return false;
          const { style } = rule;
          return (
            style.getPropertyValue("font-family").includes("Manrope") &&
            style.getPropertyValue("font-weight") === "400" &&
            style.getPropertyValue("unicode-range").includes("U+20B4") &&
            style.getPropertyValue("src").includes("data:font/woff2;base64,")
          );
        }),
      ),
    );
    expect(inlineExtendedFace, MANROPE_CYRILLIC_EXT).toBe(true);
  }

  for (const { family, glyph, usedFonts } of await renderedGlyphFonts(page)) {
    const name = `${family} glyph ${glyph}`;
    expect(usedFonts, name).toHaveLength(1);
    expect(usedFonts[0].glyphCount, name).toBe(1);
    // The installed Manrope face omits U+02BC. The browser must render the
    // canonical Ukrainian apostrophe from the configured fallback stack.
    if (family === "sans" && glyph === "ʼ") {
      expect(usedFonts[0].isCustomFont, name).toBe(false);
      expect(usedFonts[0].familyName, name).not.toMatch(/last.?resort/i);
    } else {
      expect(usedFonts[0].isCustomFont, name).toBe(true);
      expect(usedFonts[0].familyName, name).toContain(
        family === "sans" ? "Manrope" : "IBM Plex Mono",
      );
    }
  }
  await testInfo.attach("ukrainian-bundled-fonts", {
    body: await specimen.screenshot({ animations: "disabled", scale: "css" }),
    contentType: "image/png",
  });
});

test("renders Ukrainian UI glyphs through the declared fallback when the bundled faces fail", async ({
  page,
}, testInfo) => {
  await installDashboardTestState(page, { theme: "light" });
  await page.goto("/welcome");
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  // Withdraw both external and inlined declarations before laying out the sample.
  const removedFaces = await page.evaluate(() => {
    let removed = 0;
    for (const sheet of document.styleSheets) {
      for (let index = sheet.cssRules.length - 1; index >= 0; index--) {
        const rule = sheet.cssRules[index];
        if (
          rule instanceof CSSFontFaceRule &&
          /Manrope|IBM Plex Mono/u.test(
            rule.style.getPropertyValue("font-family"),
          )
        ) {
          sheet.deleteRule(index);
          removed++;
        }
      }
    }
    return removed;
  });
  const specimen = await renderTypographySample(page);

  expect(removedFaces).toBeGreaterThanOrEqual(REQUIRED_FONT_ASSETS.length + 1);
  for (const { family, glyph, usedFonts } of await renderedGlyphFonts(page)) {
    const name = `${family} fallback glyph ${glyph}`;
    expect(usedFonts, name).toHaveLength(1);
    expect(usedFonts[0].glyphCount, name).toBe(1);
    expect(usedFonts[0].isCustomFont, name).toBe(false);
    expect(usedFonts[0].familyName, name).not.toMatch(/last.?resort/i);
  }
  await testInfo.attach("ukrainian-local-font-fallback", {
    body: await specimen.screenshot({ animations: "disabled", scale: "css" }),
    contentType: "image/png",
  });
});

async function contrastUnderText(locator: Locator) {
  await locator.scrollIntoViewIfNeeded();
  const page = locator.page();
  const target = page.locator("[data-ux12-contrast-target]");
  const text = await locator.evaluate((element) => {
    const range = document.createRange();
    range.selectNodeContents(element);
    const bounds = range.getBoundingClientRect();
    const container = element.getBoundingClientRect();
    element.setAttribute("data-ux12-contrast-target", "");
    const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    for (const node of nodes) {
      const span = document.createElement("span");
      span.dataset.ux12BackdropText = "";
      node.parentNode!.insertBefore(span, node);
      span.append(node);
    }
    return {
      color: getComputedStyle(element).color,
      left: bounds.left - container.left,
      top: bounds.top - container.top,
      width: bounds.width,
      height: bounds.height,
    };
  });
  // Keep text layout but remove its paint, also under forced colors.
  let backdrop: Buffer;
  try {
    backdrop = await target.screenshot({
      scale: "css",
      style: "[data-ux12-backdrop-text] { visibility: hidden !important; }",
      timeout: 5_000,
    });
  } finally {
    await target.evaluate((element) => {
      for (const span of element.querySelectorAll(
        "[data-ux12-backdrop-text]",
      )) {
        span.replaceWith(...span.childNodes);
      }
      element.removeAttribute("data-ux12-contrast-target");
    });
  }
  return page.evaluate(
    async ({ source, text }) => {
      const image = new Image();
      image.src = `data:image/png;base64,${source}`;
      await image.decode();
      const canvas = document.createElement("canvas");
      canvas.width = image.width;
      canvas.height = image.height;
      const context = canvas.getContext("2d", { willReadFrequently: true });
      if (!context) throw new Error("A Chromium color sample needs a canvas");
      context.fillStyle = text.color;
      context.fillRect(0, 0, 1, 1);
      const foreground = context.getImageData(0, 0, 1, 1).data;
      context.drawImage(image, 0, 0);

      const left = Math.max(0, Math.ceil(text.left));
      const top = Math.max(0, Math.ceil(text.top));
      const right = Math.min(image.width, Math.floor(text.left + text.width));
      const bottom = Math.min(image.height, Math.floor(text.top + text.height));
      const pixels = context.getImageData(
        left,
        top,
        right - left,
        bottom - top,
      );
      const linear = (channel: number) => {
        const srgb = channel / 255;
        return srgb <= 0.04045 ? srgb / 12.92 : ((srgb + 0.055) / 1.055) ** 2.4;
      };
      const luminance = (red: number, green: number, blue: number) =>
        0.2126 * linear(red) + 0.7152 * linear(green) + 0.0722 * linear(blue);
      const alpha = foreground[3] / 255;
      let minimum = Infinity;
      for (let offset = 0; offset < pixels.data.length; offset += 4) {
        const [red, green, blue] = pixels.data.subarray(offset, offset + 3);
        const background = luminance(red, green, blue);
        const compositedText = luminance(
          foreground[0] * alpha + red * (1 - alpha),
          foreground[1] * alpha + green * (1 - alpha),
          foreground[2] * alpha + blue * (1 - alpha),
        );
        minimum = Math.min(
          minimum,
          (Math.max(compositedText, background) + 0.05) /
            (Math.min(compositedText, background) + 0.05),
        );
      }
      return minimum;
    },
    { source: backdrop.toString("base64"), text },
  );
}

for (const { theme, contrast, forcedColors } of THEMES) {
  test(`keeps entry and recovery controls legible in ${theme}/${contrast}/${forcedColors}`, async ({
    page,
  }, testInfo) => {
    await page.emulateMedia({ contrast, forcedColors });
    await installDashboardTestState(page, { theme });
    await page.goto("/welcome");
    await waitForDashboardSurface(page, "welcome");
    await expect(page).toHaveURL(/\/welcome(?:\?.*)?$/u);
    const root = page.locator("html");
    await expect(root).toHaveAttribute("lang", "uk");
    await expect(root).toHaveAttribute("data-theme", theme);
    await expect(root).toHaveAttribute("data-density", "comfortable");
    await expect(root).toHaveAttribute(
      "data-contrast",
      forcedColors === "active" ? "more" : contrast,
    );

    const hero = page.locator("main > section").first();
    const heading = hero.getByRole("heading", { name: "PolicyOS" });
    const primary = hero.getByRole("link", { name: "Почати роботу" });
    const secondary = hero.getByRole("link", { name: "Швидкий аналіз" });
    await expect(heading).toBeVisible();
    await expect(primary).toBeVisible();
    await expect(secondary).toBeVisible();
    await expect(primary).toHaveCSS("font-family", /Manrope/u);
    await expect(primary).toHaveCSS("height", /^\d+(?:\.\d+)?px$/u);
    await page.evaluate(() => document.fonts.ready.then(() => undefined));
    const sizes = await hero.evaluate((element) => {
      const heading = element.querySelector("h1")!;
      const action = element.querySelector("a")!;
      const label = getComputedStyle(action);
      const root = getComputedStyle(document.documentElement);
      const heightToken = root.getPropertyValue("--control-height-lg");
      return {
        actionHeight: Number.parseFloat(label.height),
        actionSize: Number.parseFloat(label.fontSize),
        expectedHeight:
          Number.parseFloat(heightToken) * Number.parseFloat(root.fontSize),
        headingSize: Number.parseFloat(getComputedStyle(heading).fontSize),
        labelFont: label.fontFamily,
        overflow: document.documentElement.scrollWidth - window.innerWidth,
      };
    });
    expect.soft(sizes.actionHeight).toBeCloseTo(sizes.expectedHeight);
    expect.soft(sizes.headingSize).toBeGreaterThan(sizes.actionSize);
    expect.soft(sizes.labelFont).toContain("Manrope");
    expect.soft(sizes.overflow).toBeLessThanOrEqual(1);

    const restingShadow = await primary.evaluate(
      (element) => getComputedStyle(element).boxShadow,
    );
    await primary.focus();
    await expect(primary).toBeFocused();
    const focusVisible = await primary.evaluate(
      (element, shadowBeforeFocus) => {
        const style = getComputedStyle(element);
        const outlined =
          style.outlineStyle !== "none" &&
          style.outlineColor !== "rgba(0, 0, 0, 0)" &&
          Number.parseFloat(style.outlineWidth) > 0;
        return (
          element.matches(":focus-visible") &&
          (outlined || style.boxShadow !== shadowBeforeFocus)
        );
      },
      restingShadow,
    );
    expect.soft(focusVisible).toBe(true);
    await testInfo.attach("welcome-focused-entry", {
      body: await hero.screenshot({ animations: "disabled", scale: "css" }),
      contentType: "image/png",
    });
    const ratios: Record<string, number> = {
      heroHeading: await contrastUnderText(heading),
      entryAction: await contrastUnderText(primary),
      secondAction: await contrastUnderText(secondary),
    };

    await page.goto("/login?next=%2Fcompose");
    const recovery = page.getByTestId("login-page");
    const genericLoginHeading = recovery.getByRole("heading");
    await expect(genericLoginHeading).toHaveText("Увійдіть, щоб продовжити");
    await expect(recovery.getByTestId("login-session-recovery")).toHaveCount(0);

    await page.goto("/compose");
    await waitForDashboardSurface(page, "composer");
    const metadata = readFixtureMetadata();
    await page.getByTestId("composer-mode-nl").click();
    await page
      .getByTestId("composer-nl-brief")
      .fill("Trigger runtime recovery flow for dashboard coverage.");
    await page
      .getByTestId(/llm-profile-/)
      .first()
      .click();
    await page
      .getByTestId("composer-nl-data-snapshot")
      .fill(metadata.data_snapshot_artifact_id);
    await applyRuntimeApiScenario(page, "401");
    await page.getByTestId("composer-launch-nl").click();
    await waitForDashboardSurface(page, "login");
    await expect(page).toHaveURL(
      /\/login\?next=%2Fcompose&reason=(?:runtime_unauthorized|auth_refresh_failed)/u,
    );
    const sessionRecovery = page.getByTestId("login-session-recovery");
    const recoveryHeading = recovery.getByRole("heading");
    await expect(recoveryHeading).toHaveText("Увійдіть, щоб продовжити");
    const returnDestination = recovery.getByText(/\/compose/u);
    const retry = recovery.getByRole("button", {
      name: "Відкрити сторінку ще раз",
    });
    await expect(sessionRecovery).toBeVisible();
    await expect(sessionRecovery).toHaveText(
      "Не вдалося підтвердити сесію runtime. Увійдіть, щоб відкрити потрібну сторінку.",
    );
    await expect(returnDestination).toBeVisible();
    await expect(retry).toBeEnabled();
    await page.evaluate(() => document.fonts.ready.then(() => undefined));
    await testInfo.attach("session-recovery", {
      body: await recovery.screenshot({ animations: "disabled", scale: "css" }),
      contentType: "image/png",
    });
    ratios.recoveryHeading = await contrastUnderText(recoveryHeading);
    ratios.recoveryMessage = await contrastUnderText(sessionRecovery);
    ratios.recoveryDestination = await contrastUnderText(returnDestination);
    ratios.recoveryAction = await contrastUnderText(retry);
    await testInfo.attach("ux12-text-contrast", {
      body: JSON.stringify({ ...sizes, focusVisible, ratios }),
      contentType: "application/json",
    });
    for (const [name, ratio] of Object.entries(ratios)) {
      const minimum = name.endsWith("Heading") ? 3 : 4.5;
      expect.soft(ratio, name).toBeGreaterThanOrEqual(minimum);
    }

    await clearRuntimeApiScenarios(page);
    const restoredSessionResponse = page.waitForResponse((response) => {
      return new URL(response.url()).pathname === "/api/v1/auth/me";
    });
    await retry.click();
    await expect(page).toHaveURL(/\/compose(?:\?.*)?$/u);
    await waitForDashboardSurface(page, "composer");
    expect((await restoredSessionResponse).ok()).toBe(true);
  });
}

test("@s2ab measures governance targets on both overview layouts", async ({
  page,
}, testInfo) => {
  const metadata = readFixtureMetadata();
  const overviewScreens = [
    {
      name: "summary",
      path: `/runs/${encodeURIComponent(metadata.core_run_id)}/overview`,
    },
    {
      name: "expanded trust",
      path: `/runs/${encodeURIComponent(metadata.core_run_id)}/overview?trust=expanded`,
    },
  ];

  await installDashboardTestState(page);
  for (const screen of overviewScreens) {
    await page.goto(screen.path);
    await waitForDashboardSurface(page, "run-overview");

    const controls = page.getByTestId("governance-pass-grid-controls");
    await expect(controls).toBeVisible();
    const measurements = await controls
      .getByRole("button")
      .evaluateAll((buttons) =>
        buttons.map((button) => {
          const bounds = button.getBoundingClientRect();
          return {
            label: button.getAttribute("aria-label"),
            width: bounds.width,
            height: bounds.height,
          };
        }),
      );

    expect(
      measurements.length,
      `${screen.name} on ${testInfo.project.name}`,
    ).toBeGreaterThan(0);
    for (const control of measurements) {
      expect(
        control.width,
        `${screen.name} ${control.label} width on ${testInfo.project.name}`,
      ).toBeGreaterThanOrEqual(24);
      expect(
        control.height,
        `${screen.name} ${control.label} height on ${testInfo.project.name}`,
      ).toBeGreaterThanOrEqual(24);
    }
  }
});
