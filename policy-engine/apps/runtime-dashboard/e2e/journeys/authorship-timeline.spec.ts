import { expect, test, type Locator } from "@playwright/test";

import {
  installDashboardTestState,
  readFixtureMetadata,
  waitForDashboardSurface,
} from "../helpers/runtime-dashboard";

function timelineEntries(timeline: Locator) {
  return timeline.locator("ol > li").evaluateAll((entries) =>
    entries.map((entry) => ({
      text: entry.textContent,
      sourceHref: entry.querySelector("a")?.getAttribute("href"),
      timestamp: entry.querySelector("time")?.getAttribute("datetime"),
    })),
  );
}

test("the selected run keeps authorship history available across responsive layouts", async ({
  page,
}) => {
  const metadata = readFixtureMetadata();
  const runId = metadata.core_run_id;
  const decisionPacketId = metadata.decision_packet_artifact_id;
  expect(decisionPacketId).toBeTruthy();

  await page.setViewportSize({ width: 393, height: 852 });
  await installDashboardTestState(page);
  await page.addInitScript(() => {
    window.localStorage.setItem("polisyos.runtime.locale", "uk");
    window.localStorage.setItem(
      "polisyos.runtime.preferences",
      JSON.stringify({
        state: { authorshipHighlightMode: "prominent" },
        version: 3,
      }),
    );
  });

  await page.goto(`/runs/${encodeURIComponent(runId)}/overview`);
  await waitForDashboardSurface(page, "run-overview");
  await expect(page.getByTestId("overview-reading-view-link")).toBeVisible();
  const citation = page
    .getByTestId("run-decision-packet")
    .locator('[data-author="citation"]')
    .getByRole("link");
  await expect(citation).toBeVisible();
  const sourceHref = (await citation.getAttribute("href")) ?? "";
  const source = new URL(sourceHref, page.url());
  expect(source.pathname).toBe("/evidence");
  expect(source.searchParams.get("artifactId")).toBe(decisionPacketId);
  expect(source.searchParams.get("focus")).toBe("artifact");
  expect(source.searchParams.get("runId")).toBe(runId);

  const timeline = page.getByRole("complementary", {
    name: "Історія авторства",
  });
  const show = timeline.getByRole("button", {
    name: "Показати історію авторства",
  });
  const hide = timeline.getByRole("button", {
    name: "Приховати історію авторства",
  });
  const list = timeline.locator("ol");
  await expect(show).toBeVisible();
  await expect(show).toHaveAttribute("aria-expanded", "false");
  await expect(list).toBeHidden();

  await show.focus();
  await page.keyboard.press("Enter");
  await expect(hide).toBeFocused();
  await expect(hide).toHaveAttribute("aria-expanded", "true");
  await expect(list).toBeVisible();
  await expect(timeline.getByText("Drafter", { exact: true })).toBeVisible();
  const narrowEntries = await timelineEntries(timeline);
  expect(narrowEntries.some((entry) => entry.sourceHref === sourceHref)).toBe(
    true,
  );

  await page.keyboard.press("Tab");
  await expect(timeline.getByRole("link").first()).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(show).toBeFocused();
  await expect(list).toBeHidden();

  await page.setViewportSize({ width: 1440, height: 900 });
  await expect(show).toBeHidden();
  await expect(list).toHaveCount(1);
  await expect(list).toBeVisible();
  expect(await timelineEntries(timeline)).toEqual(narrowEntries);
});
