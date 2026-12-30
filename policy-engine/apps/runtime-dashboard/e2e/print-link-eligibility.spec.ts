import { readFile } from "node:fs/promises";

import { expect, test } from "@playwright/test";
import postcss from "postcss";

async function printRules(path: string): Promise<string> {
  const css = await readFile(new URL(path, import.meta.url), "utf8");
  return postcss
    .parse(css)
    .nodes.filter(
      (node) =>
        node.type === "atrule" &&
        node.name === "media" &&
        node.params === "print",
    )
    .join("\n");
}

const projections = {
  dashboard: [
    "../src/styles/media.css",
    "../src/styles/print.css",
    "../src/styles.css",
  ],
  atlas: ["../../../packages/atlas-ui/src/generated/tokens.css"],
};

for (const [name, files] of Object.entries(projections)) {
  test(`${name} print cascade only expands eligible link targets`, async ({
    page,
  }) => {
    await page.emulateMedia({ media: "print" });
    await page.setContent(`
      <a id="plain" href="/docs/plain">Docs</a>
      <a id="public" href="/public/decisions/public">Public</a>
      <a id="key" href="/view?ArtifactRefKey=protected">Local</a>
      <section data-run-paper-document="true">
        <a id="hidden" href="/runs/hidden">Internal</a>
        <a id="eligible" data-paper-link-eligible="true" href="/evidence/selected">Evidence</a>
        <a id="key-paper" data-paper-link-eligible="true" href="/view?artifactRefKey=protected">Local</a>
        <a id="public-paper" data-paper-link-eligible="true" href="/public/decisions/public">Public</a>
      </section>
      <div class="atlas-deck-slide">First</div>
      <div class="atlas-deck-slide">Last</div>
    `);
    const rules = await Promise.all(files.map(printRules));
    await page.addStyleTag({ content: rules.join("\n") });
    const targets = await page
      .locator("a")
      .evaluateAll((links) =>
        Object.fromEntries(
          links.map((link) => [
            link.id,
            getComputedStyle(link, "::after").content,
          ]),
        ),
      );
    expect(targets.plain).toContain("/docs/plain");
    expect(targets.eligible).toContain("/evidence/selected");
    for (const id of ["public", "key", "hidden", "key-paper", "public-paper"]) {
      expect(targets[id], id).toMatch(/^(none|normal)$/);
    }
    const slides = page.locator(".atlas-deck-slide");
    await expect(slides.first()).toHaveCSS("break-inside", "avoid");
    await expect(slides.first()).toHaveCSS("break-after", "page");
    await expect(slides.last()).toHaveCSS("break-after", "auto");
  });
}
