import { expect, test } from "@playwright/test";

const AUTH_ME_RESPONSE = {
  meta: {
    generated_at: "2026-03-10T00:00:00.000Z",
    request_id: "fg28-contrast-enforcer",
    source_kinds: [],
  },
  user_id: "fixture-analyst",
  display_name: "Fixture Analyst",
  tenant_id: "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
  principal_type: "user",
  cell_id: "cell-a",
  roles: ["analyst"],
  permissions: [
    "dashboard.view",
    "evidence.promotions.approve",
    "evidence.promotions.reject",
    "evidence.review",
    "evidence.view",
    "knowledge.view",
    "mode.analyst",
    "platform.view",
    "runs.launch",
    "runs.review",
    "runs.view",
  ],
  mfa_verified: true,
  feature_overrides: {
    enableReviewCollaboration: false,
  },
};

test("mounted developer scan reports its known failures and clipped list", async ({
  page,
}) => {
  await page.addInitScript(() => {
    window.localStorage.setItem("polisyos.runtime.locale", "en");
  });
  await page.route("**/api/v1/auth/me", (route) =>
    route.fulfill({ json: AUTH_ME_RESPONSE }),
  );

  await page.goto("/login");
  await expect(page.locator("#root")).toBeAttached();

  const overlay = page.locator('[data-a11y-overlay="true"]');
  await expect(overlay).toBeVisible();
  const findingsSummary = overlay.getByText(
    /Contrast or exemption findings?: \d+/,
  );
  await expect(findingsSummary).toBeVisible();
  const readFindingCount = async () => {
    const summary = await findingsSummary.textContent();
    const count = summary?.match(/:\s*(\d+)/)?.[1];
    if (!count) {
      throw new Error(`finding count was not available in ${summary}`);
    }
    return Number(count);
  };
  const baselineFindingCount = await readFindingCount();

  await page.evaluate(() => {
    const appRoot = document.getElementById("root");
    if (!appRoot) {
      throw new Error("runtime-dashboard app root did not mount");
    }

    const controls = document.createDocumentFragment();
    for (let index = 0; index < 13; index += 1) {
      const element = document.createElement("p");
      element.id = `fg28-known-contrast-${index.toString().padStart(2, "0")}`;
      element.style.backgroundColor = "rgb(255, 255, 255)";
      element.style.color = "rgb(255, 255, 255)";
      element.textContent = `Known contrast violation ${index.toString().padStart(2, "0")}`;
      controls.append(element);
    }

    document.body.insertBefore(controls, appRoot);
  });

  const findingsCount = baselineFindingCount + 13;
  await expect.poll(readFindingCount).toBe(findingsCount);

  const coverageSummary = overlay.getByText(
    /Checked \d+ labeled elements? that passed this scan's layout and labeling filters/,
  );
  await expect(coverageSummary).toBeVisible();
  const checkedCount = Number(
    (await coverageSummary.textContent())?.match(/Checked (\d+)/)?.[1],
  );
  expect(checkedCount).toBeGreaterThanOrEqual(13);

  const truncationSummary = overlay.getByText(
    /Showing 12 of \d+; list truncated\./,
  );
  await expect(truncationSummary).toBeVisible();
  const [shownCount, reportedCount] = (
    (await truncationSummary.textContent())?.match(/Showing (\d+) of (\d+)/) ??
    []
  )
    .slice(1)
    .map(Number);
  expect(shownCount).toBe(12);
  expect(reportedCount).toBe(findingsCount);

  await overlay.getByRole("button", { name: "Show" }).click();
  const findingList = overlay.getByRole("list");
  await expect(findingList.getByRole("listitem")).toHaveCount(12);
  await expect(findingList).toContainText("#fg28-known-contrast-00");
  await expect(findingList).not.toContainText("#fg28-known-contrast-12");
});
