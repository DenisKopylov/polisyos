import { readFile } from "node:fs/promises";

import { expect, test } from "@playwright/test";

import { evidenceArtifactRefKey } from "../../src/shared/lib/domain/evidence";
import {
  installDashboardTestState,
  readFixtureMetadata,
  waitForDashboardSurface,
} from "../helpers/runtime-dashboard";

const VALID_AT = "2026-02-11T12:00:00Z";
const TX_AT = "2026-02-11T12:05:00Z";

function asRecord(value: unknown, label: string): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new TypeError(`${label} must be an object`);
  }
  return value as Record<string, unknown>;
}

function asString(value: unknown, label: string): string {
  if (typeof value !== "string" || value.length === 0) {
    throw new TypeError(`${label} must be a non-empty string`);
  }
  return value;
}

function isoInstant(value: unknown, label: string): string {
  const instant = asString(value, label);
  const parsed = new Date(instant);
  if (!Number.isFinite(parsed.getTime())) {
    throw new TypeError(`${label} must be an ISO instant`);
  }
  return parsed.toISOString();
}

test("selected draft HTML carries the actual render profile and temporal scope", async ({
  page,
}) => {
  const artifactId = readFixtureMetadata().decision_packet_artifact_id;
  if (!artifactId) {
    throw new Error("stock decision packet fixture is unavailable");
  }

  await installDashboardTestState(page);
  await page.addInitScript(() => {
    window.localStorage.setItem("polisyos.runtime.locale", "en");
  });

  const manifestPath = `/api/v1/artifacts/${artifactId}`;
  const manifestResponsePromise = page.waitForResponse((response) => {
    const request = response.request();
    return (
      request.method() === "GET" &&
      decodeURIComponent(new URL(response.url()).pathname) === manifestPath
    );
  });
  await page.goto(`/artifacts/${artifactId}?tab=content`);
  await waitForDashboardSurface(page, "artifact");
  const manifestResponse = await manifestResponsePromise;
  expect(manifestResponse.status()).toBe(200);
  const manifest = asRecord(
    asRecord(await manifestResponse.json(), "manifest response").artifact,
    "artifact manifest",
  );
  const selectedRef = {
    artifact_id: asString(manifest.artifact_id, "manifest artifact id"),
    kind: asString(manifest.kind, "manifest artifact kind"),
    media_type: asString(manifest.media_type, "manifest media type"),
    manifest_profile_sha256: asString(
      manifest.manifest_profile_sha256,
      "manifest profile",
    ),
  };
  expect(selectedRef.artifact_id).toBe(artifactId);
  expect(selectedRef.manifest_profile_sha256).toMatch(/^sha256:[0-9a-f]{64}$/u);

  const renderPath = `/api/v1/artifacts/${artifactId}/render`;
  const renderResponsePromise = page.waitForResponse((response) => {
    const request = response.request();
    return (
      request.method() === "POST" &&
      decodeURIComponent(new URL(response.url()).pathname) === renderPath
    );
  });
  await page.goto(
    `/artifacts/${artifactId}?tab=bureaucratic&artifactRefKey=${encodeURIComponent(evidenceArtifactRefKey(selectedRef))}&valid_at=${encodeURIComponent(VALID_AT)}&tx_at=${encodeURIComponent(TX_AT)}`,
  );
  await waitForDashboardSurface(page, "artifact");
  await expect(page.getByTestId("artifact-reference-selection")).toContainText(
    evidenceArtifactRefKey(selectedRef),
  );
  await page.getByLabel("Document jurisdiction").selectOption("ua");

  const renderResponse = await renderResponsePromise;
  expect(renderResponse.status()).toBe(200);
  const renderPayload: unknown = await renderResponse.json();
  const renderDocument = asRecord(
    asRecord(renderPayload, "render response").document,
    "render document",
  );
  const renderMetadata = asRecord(
    renderDocument.metadata,
    "render document metadata",
  );
  const renderedScope = asRecord(
    renderDocument.temporal_scope,
    "rendered temporal scope",
  );

  expect(isoInstant(renderedScope.valid_at, "document.valid_at")).toBe(
    new Date(VALID_AT).toISOString(),
  );
  expect(isoInstant(renderedScope.tx_at, "document.tx_at")).toBe(
    new Date(TX_AT).toISOString(),
  );

  const sourceProfile = asString(
    renderMetadata.source_manifest_profile_sha256,
    "source manifest profile",
  );
  expect(renderDocument.packet_id).toBe(selectedRef.artifact_id);
  expect(renderMetadata.source_artifact_kind).toBe(selectedRef.kind);
  expect(renderMetadata.source_media_type).toBe(selectedRef.media_type);
  expect(sourceProfile).toBe(selectedRef.manifest_profile_sha256);
  expect(
    isoInstant(
      renderResponse.headers()["x-policyos-export-as-of"],
      "render export as-of header",
    ),
  ).toBe(new Date(VALID_AT).toISOString());
  const draft = page.locator(".bureaucratic-document");
  await expect(draft).toBeVisible();
  await expect(
    draft
      .getByTestId("time-semantics-valid-at")
      .getByText(isoInstant(renderedScope.valid_at, "document.valid_at"), {
        exact: true,
      }),
  ).toBeVisible();
  await expect(
    draft
      .getByTestId("time-semantics-tx-at")
      .getByText(isoInstant(renderedScope.tx_at, "document.tx_at"), {
        exact: true,
      }),
  ).toBeVisible();
  await expect(page.getByRole("button", { name: "Print" })).toBeEnabled();
  await expect(
    page.getByRole("button", { name: "DOCX unavailable" }),
  ).toBeDisabled();

  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("button", { name: "Download HTML" }).click();
  const download = await downloadPromise;
  const downloadPath = await download.path();
  if (!downloadPath) {
    throw new Error("browser did not provide the downloaded HTML bytes");
  }
  const html = await readFile(downloadPath, "utf8");
  const exportedPage = await page.context().newPage();
  await exportedPage.setContent(html);

  expect(await exportedPage.title()).toBe(
    asString(renderDocument.title, "render title"),
  );
  expect(await exportedPage.locator("html").getAttribute("lang")).toBe(
    asString(renderDocument.language, "render language"),
  );
  await expect(
    exportedPage.locator('article[data-document-status="draft"]'),
  ).toBeVisible();
  expect(
    await exportedPage
      .locator('meta[name="polisyos:watermark"]')
      .getAttribute("content"),
  ).toBe("Generated by PolicyOS / Draft / Not an official state document");
  expect(
    await exportedPage
      .locator('meta[name="polisyos:legal-review-status"]')
      .getAttribute("content"),
  ).toBe("pending_external_review");

  const selectedScopeJson = await exportedPage
    .locator('meta[name="polisyos:selected-temporal-scope"]')
    .getAttribute("content");
  if (!selectedScopeJson) {
    throw new Error("downloaded HTML omitted its selected temporal scope");
  }
  const exportedScope = asRecord(
    JSON.parse(selectedScopeJson) as unknown,
    "exported temporal scope",
  );
  expect(isoInstant(exportedScope.valid_at, "export.valid_at")).toBe(
    new Date(VALID_AT).toISOString(),
  );
  expect(isoInstant(exportedScope.tx_at, "export.tx_at")).toBe(
    new Date(TX_AT).toISOString(),
  );
  expect(
    await exportedPage
      .locator('meta[name="polisyos:selected-temporal-scope-status"]')
      .getAttribute("content"),
  ).toBe("selected");

  const packetId = asString(renderDocument.packet_id, "render packet ID");
  const sourceKind = asString(
    renderMetadata.source_artifact_kind,
    "source artifact kind",
  );
  const sourceMediaType = asString(
    renderMetadata.source_media_type,
    "source media type",
  );
  const packetHref = await exportedPage
    .locator("header dt + dd a")
    .getAttribute("href");
  if (!packetHref) {
    throw new Error("downloaded HTML omitted its exact packet source link");
  }
  const packetUrl = new URL(packetHref, "http://127.0.0.1:5173");
  const sourceRefKey = packetUrl.searchParams.get("artifactRefKey");
  if (!sourceRefKey) {
    throw new Error(
      "downloaded HTML source link omitted its typed profile ref",
    );
  }
  expect(JSON.parse(sourceRefKey) as unknown).toEqual([
    packetId,
    sourceKind,
    sourceMediaType,
    sourceProfile,
  ]);

  const quantity = exportedPage.locator(
    '[data-quantity-metric="policy_cost"][data-quantity-unit-code="USD"]',
  );
  await expect(quantity).toHaveCount(1);
  await expect(quantity).toContainText("100");
  await expect(quantity).toContainText("USD");

  await exportedPage.close();
});
