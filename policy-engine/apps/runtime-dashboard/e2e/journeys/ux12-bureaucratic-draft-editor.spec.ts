import { expect, test, type Page } from "@playwright/test";

import type { EvidenceArtifactRef } from "../../src/shared/lib/domain/evidence";
import { evidenceArtifactRefKey } from "../../src/shared/lib/domain/evidence";
import {
  installDashboardTestState,
  readFixtureMetadata,
  waitForDashboardSurface,
} from "../helpers/runtime-dashboard";

const EXACT_DIGEST = /^sha256:[0-9a-f]{64}$/u;

test("saved bureaucratic edits reopen by exact ref and respect source export authority", async ({
  page,
}) => {
  const selectedRef = await openSelectedPacket(page);

  const renderResponsePromise = page.waitForResponse((response) => {
    const request = response.request();
    return (
      request.method() === "POST" &&
      new URL(response.url()).pathname ===
        artifactEndpointPath(selectedRef.artifact_id, "/render")
    );
  });
  await page.goto(
    `/artifacts/${selectedRef.artifact_id}?tab=bureaucratic&artifactRefKey=${encodeURIComponent(evidenceArtifactRefKey(selectedRef))}`,
  );
  await waitForDashboardSurface(page, "artifact");
  await page.getByLabel("Document jurisdiction").selectOption("ua");
  const rendered = await renderResponsePromise;
  expect(rendered.status()).toBe(200);
  const initialRender = record(await rendered.json(), "initial render");
  expect(
    record(initialRender.document, "initial render document").language,
  ).toBe("uk");

  const editor = page.getByRole("region", { name: "Edit permitted text" });
  const languageSelect = page.getByLabel("Document language");
  await expect(languageSelect).toHaveValue("uk");
  const englishRenderPromise = page.waitForResponse((response) => {
    return (
      response.request().method() === "POST" &&
      new URL(response.url()).pathname ===
        artifactEndpointPath(selectedRef.artifact_id, "/render")
    );
  });
  await languageSelect.selectOption("en");
  const englishRender = await englishRenderPromise;
  expect(englishRender.status()).toBe(200);
  const englishDocument = record(
    record(await englishRender.json(), "English render").document,
    "English render document",
  );
  expect(englishDocument.language).toBe("en");
  await expect(languageSelect).toHaveValue("en");
  await expect(
    editor.getByRole("textbox", { name: "Editable text" }),
  ).toBeVisible();

  const edit = editor.getByRole("textbox", { name: "Editable text" });
  await edit.fill("English operator note for review.");
  const saveResponsePromise = page.waitForResponse((response) => {
    const request = response.request();
    return (
      request.method() === "POST" &&
      new URL(response.url()).pathname ===
        artifactEndpointPath(selectedRef.artifact_id, "/drafts")
    );
  });
  const readResponsePromise = page.waitForResponse((response) => {
    const request = response.request();
    const pathname = new URL(response.url()).pathname;
    return (
      request.method() === "GET" &&
      pathname.startsWith(
        artifactEndpointPath(selectedRef.artifact_id, "/drafts/"),
      ) &&
      !pathname.endsWith("/export")
    );
  });
  await editor
    .getByRole("button", { name: "Save as a new draft version" })
    .click();
  const savedResponse = await saveResponsePromise;
  expect(savedResponse.status()).toBe(201);

  const saved = record(await savedResponse.json(), "draft save response");
  const savedDraftRef = record(saved.draft_ref, "draft ref");
  const savedSourceRef = record(saved.source_ref, "draft source ref");
  expect(savedSourceRef.artifact_id).toBe(selectedRef.artifact_id);
  expect(savedSourceRef.manifest_profile_sha256).toBe(
    selectedRef.manifest_profile_sha256,
  );
  expect(saved.draft_version).toBe(1);
  expect(saved.schema_version).toBe("bureaucratic-draft.v1");
  expect(savedDraftRef.kind).toBe("runtime.bureaucratic_draft");
  expect(savedDraftRef.manifest_profile_sha256).toMatch(EXACT_DIGEST);
  expect(saved.source_packet_sha256).toMatch(EXACT_DIGEST);
  expect(saved.rule_version_status).toBe("not_established");
  expect(saved.rule_version_ref).toBeNull();
  const savedChanges = saved.changed_fields as Array<Record<string, unknown>>;
  expect(savedChanges).toHaveLength(1);
  expect(savedChanges[0]).toMatchObject({
    block_id: "operator_note",
    field: "text",
    after_sha256: expect.stringMatching(EXACT_DIGEST),
    language: "en",
  });
  const readResponse = await readResponsePromise;
  expect(readResponse.status()).toBe(200);
  const reopened = record(await readResponse.json(), "draft read response");
  expect(reopened).toMatchObject({
    schema_version: saved.schema_version,
    source_packet_sha256: saved.source_packet_sha256,
    rule_version_status: saved.rule_version_status,
    changed_fields: saved.changed_fields,
  });
  expect(record(reopened.document, "reopened draft document").language).toBe(
    "en",
  );
  expect(JSON.stringify(reopened.document)).toContain(
    "English operator note for review.",
  );
  expect(new URL(readResponse.url()).pathname).toBe(
    artifactEndpointPath(
      selectedRef.artifact_id,
      `/drafts/${encodeURIComponent(
        string(savedDraftRef.artifact_id, "saved draft artifact id"),
      )}`,
    ),
  );
  expect(
    new URL(readResponse.url()).searchParams.get("manifest_profile_sha256"),
  ).toBe(savedDraftRef.manifest_profile_sha256);
  await expect(
    editor.getByRole("button", { name: "Draft version 1", exact: true }),
  ).toBeVisible();

  const downloadNames: string[] = [];
  page.on("download", (download) => {
    downloadNames.push(download.suggestedFilename());
  });
  const htmlExportResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url());
    return (
      response.request().method() === "GET" &&
      url.pathname.endsWith("/export") &&
      url.searchParams.get("format") === "html"
    );
  });
  await editor.getByRole("button", { name: "Download HTML" }).click();
  const htmlExportResponse = await htmlExportResponsePromise;
  expect(htmlExportResponse.status()).toBe(409);
  const htmlDenial = record(
    await htmlExportResponse.json(),
    "saved draft HTML export denial",
  );
  expect(htmlDenial.code).toBe("authority_surface_admission_blocked");
  const htmlDecision = record(
    record(htmlDenial.extensions, "HTML denial extensions")
      .authority_surface_decision,
    "HTML authority decision",
  );
  expect(htmlDecision.reason).toBe("authority_purpose_forbidden");
  expect(htmlDecision.may_not_use_for).toEqual(
    expect.arrayContaining(["publication"]),
  );
  expect(htmlDenial).not.toHaveProperty("content");
  expect(htmlDenial).not.toHaveProperty("content_base64");
  await expect(editor.getByRole("alert")).toHaveText(
    "This source does not authorize exporting this saved draft. No file was created.",
  );
  expect(downloadNames).toEqual([]);

  const docxExportResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url());
    return (
      response.request().method() === "GET" &&
      url.pathname.endsWith("/export") &&
      url.searchParams.get("format") === "docx"
    );
  });
  await editor.getByRole("button", { name: "Download editable DOCX" }).click();
  const docxExportResponse = await docxExportResponsePromise;
  expect(docxExportResponse.status()).toBe(409);
  const docxDenial = record(
    await docxExportResponse.json(),
    "saved draft DOCX export denial",
  );
  expect(docxDenial.code).toBe("authority_surface_admission_blocked");
  expect(docxDenial).not.toHaveProperty("content");
  expect(docxDenial).not.toHaveProperty("content_base64");
  expect(downloadNames).toEqual([]);
});

test("stale saved source is visible and cannot be edited or exported as current", async ({
  page,
}) => {
  const selectedRef = await openSelectedPacket(page);
  await installStaleDraftReadRoute(page);
  await page.goto(
    `/artifacts/${selectedRef.artifact_id}?tab=bureaucratic&artifactRefKey=${encodeURIComponent(evidenceArtifactRefKey(selectedRef))}`,
  );
  await waitForDashboardSurface(page, "artifact");
  await page.getByLabel("Document jurisdiction").selectOption("ua");
  const editor = page.getByRole("region", { name: "Edit permitted text" });
  const field = editor.getByRole("textbox", { name: "Editable text" });
  await field.fill("Draft with a source that becomes stale.");
  await editor
    .getByRole("button", { name: "Save as a new draft version" })
    .click();

  await expect(
    editor.getByText(
      "This draft uses a stale source profile and cannot be exported as current.",
    ),
  ).toBeVisible();
  await expect(field).not.toBeVisible();
  await expect(
    editor.getByRole("button", { name: "Download HTML" }),
  ).toBeDisabled();
  await expect(
    editor.getByRole("button", { name: "Download editable DOCX" }),
  ).toBeDisabled();
});

async function openSelectedPacket(page: Page): Promise<EvidenceArtifactRef> {
  await installDashboardTestState(page);
  await page.addInitScript(() => {
    window.localStorage.setItem("polisyos.runtime.locale", "en");
  });
  const artifactId = readFixtureMetadata().decision_packet_artifact_id;
  if (!artifactId)
    throw new Error("stock decision packet fixture is unavailable");
  const manifestPromise = page.waitForResponse((response) => {
    return (
      response.request().method() === "GET" &&
      new URL(response.url()).pathname === artifactEndpointPath(artifactId)
    );
  });
  await page.goto(`/artifacts/${artifactId}?tab=content`);
  await waitForDashboardSurface(page, "artifact");
  const response = await manifestPromise;
  expect(response.status()).toBe(200);
  const manifest = record(
    record(await response.json(), "manifest").artifact,
    "artifact",
  );
  return {
    artifact_id: string(manifest.artifact_id, "artifact id"),
    kind: string(manifest.kind, "artifact kind"),
    media_type: string(manifest.media_type, "artifact media type"),
    manifest_profile_sha256: string(
      manifest.manifest_profile_sha256,
      "artifact profile",
    ),
  };
}

function artifactEndpointPath(artifactId: string, suffix = ""): string {
  return `/api/v1/artifacts/${encodeURIComponent(artifactId)}${suffix}`;
}

async function installStaleDraftReadRoute(page: Page) {
  await page.route("**/api/v1/artifacts/*/drafts/*", async (route) => {
    const url = new URL(route.request().url());
    if (
      route.request().method() !== "GET" ||
      url.pathname.endsWith("/export")
    ) {
      await route.continue();
      return;
    }
    const upstream = await route.fetch();
    if (!upstream.ok()) {
      await route.fulfill({ response: upstream });
      return;
    }
    const payload = record(await upstream.json(), "saved draft response");
    await route.fulfill({
      response: upstream,
      body: JSON.stringify({
        ...payload,
        currentness: "stale",
        currentness_reason: "source_profile_changed",
        recheck_status: "source_profile_changed",
        editable_paths: [],
      }),
      headers: { ...upstream.headers(), "content-type": "application/json" },
    });
  });
}

function record(value: unknown, label: string): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new TypeError(`${label} must be an object`);
  }
  return value as Record<string, unknown>;
}

function string(value: unknown, label: string): string {
  if (typeof value !== "string" || value.length === 0) {
    throw new TypeError(`${label} must be a non-empty string`);
  }
  return value;
}
