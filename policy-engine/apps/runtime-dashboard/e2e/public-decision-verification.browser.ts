import { readFile, stat } from "node:fs/promises";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";

import { expect, test } from "@playwright/test";

const dashboardRoot = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
);
const fixtureRoot = path.resolve(
  dashboardRoot,
  "../../_build/apps/runtime-dashboard/public-verification",
);
const metadataPath = path.join(fixtureRoot, "metadata.json");

type FixtureMetadata = {
  record_id: string;
  title: string;
  record_blob_sha256: string;
  record_blob_byte_size: number;
  record_signature_sha256: string;
  record_signature_byte_size: number;
  record_signature_mode: number;
  fixture_registered_routes: string[];
  fixture_app_test_routes: string[];
  fixture_openapi_test_paths: string[];
};

type FixtureAccess = {
  record_id: string;
  control_url: string;
  damage_token: string;
  crash_token: string;
};

const assertLoopbackControl = (url: URL) => {
  expect(url.protocol).toBe("http:");
  expect(url.hostname).toBe("127.0.0.1");
  expect(url.username).toBe("");
  expect(url.password).toBe("");
  expect(url.port).not.toBe("");
};

test("real verification service recovers after its scoped signature controller crashes", async ({
  page,
}) => {
  const metadata = JSON.parse(
    await readFile(metadataPath, "utf8"),
  ) as FixtureMetadata;
  const accessPath = path.join(
    fixtureRoot,
    "signature-control-access-" + metadata.record_id + ".json",
  );
  const accessPermissions = await stat(accessPath);
  expect(accessPermissions.mode & 0o077).toBe(0);
  const access = JSON.parse(
    await readFile(accessPath, "utf8"),
  ) as FixtureAccess;
  expect(access.record_id).toBe(metadata.record_id);
  const controlBase = new URL(access.control_url);
  assertLoopbackControl(controlBase);
  expect(controlBase.pathname).toBe(
    "/signature/" + encodeURIComponent(metadata.record_id),
  );

  const controlUrl = (action: string) => {
    const endpoint = new URL(controlBase);
    endpoint.pathname = controlBase.pathname + "/" + action;
    assertLoopbackControl(endpoint);
    return endpoint.toString();
  };
  const recordUrl = "/public/decisions/" + metadata.record_id;
  const realVerdict = () =>
    page
      .waitForEvent("requestfinished", (request) => {
        const url = new URL(request.url());
        return (
          url.pathname === "/api/v1/public-decisions/verification" &&
          url.searchParams.get("record_id") === metadata.record_id
        );
      })
      .then(async (request) => {
        const response = await request.response();
        if (!response) throw new Error("verification_response_missing");
        return response;
      });

  expect(metadata.fixture_registered_routes).toContain(
    "GET /api/v1/public-decisions/verification",
  );
  expect(metadata.fixture_app_test_routes).toEqual([]);
  expect(metadata.fixture_openapi_test_paths).toEqual([]);

  const firstResponse = realVerdict();
  await page.goto(recordUrl);
  const authenticated = await (await firstResponse).json();
  expect(authenticated.report_authentication).toBe("verified");
  expect(authenticated.cryptographic_signature).toBe("valid");
  expect(authenticated.report_key_status).toBe("trusted");
  expect(authenticated.promoted_record).toBeNull();
  await expect(
    page.getByText("Verification record authenticated", { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: metadata.title }),
  ).toBeVisible();
  for (const [dimension, value] of Object.entries(authenticated.dimensions)) {
    expect(value).toBe("not_established");
    await expect(
      page.getByTestId("verification-dimension-" + dimension),
    ).toContainText("Not established");
  }
  await expect(
    page.getByText("Decision verified", { exact: true }),
  ).toHaveCount(0);
  await expect(page.getByTestId("publication-packet-panel")).toHaveCount(0);

  const damageUrl = controlUrl("damage");
  const crashUrl = controlUrl("crash");
  const prematureCrash = await page.request.post(crashUrl, {
    headers: { "x-policyos-fixture-crash-token": access.crash_token },
    maxRedirects: 0,
  });
  expect(prematureCrash.status()).toBe(409);

  const missingToken = await page.request.post(damageUrl, {
    maxRedirects: 0,
  });
  expect(missingToken.status()).toBe(404);
  const foreignUrl = new URL(controlBase);
  foreignUrl.pathname =
    "/signature/" +
    encodeURIComponent(metadata.record_id + "-foreign") +
    "/damage";
  assertLoopbackControl(foreignUrl);
  const foreignArtifact = await page.request.post(foreignUrl.toString(), {
    headers: { "x-policyos-fixture-token": access.damage_token },
    maxRedirects: 0,
  });
  expect(foreignArtifact.status()).toBe(404);

  const damaged = await page.request.post(damageUrl, {
    headers: { "x-policyos-fixture-token": access.damage_token },
    maxRedirects: 0,
  });
  expect(damaged.ok()).toBeTruthy();
  const damagedControl = (await damaged.json()) as {
    ok: boolean;
    action: string;
    record_id: string;
    signature_sha256_before: string;
    signature_byte_size_before: number;
    signature_sha256_after: string;
    signature_byte_size_after: number;
  };
  expect(damagedControl.ok).toBeTruthy();
  expect(damagedControl.action).toBe("damage");
  expect(damagedControl.record_id).toBe(metadata.record_id);
  expect(damagedControl.signature_sha256_before).toBe(
    metadata.record_signature_sha256,
  );
  expect(damagedControl.signature_byte_size_before).toBe(
    metadata.record_signature_byte_size,
  );
  expect(damagedControl.signature_sha256_after).not.toBe(
    metadata.record_signature_sha256,
  );

  const replayedSecret = await page.request.post(damageUrl, {
    headers: { "x-policyos-fixture-token": access.damage_token },
    maxRedirects: 0,
  });
  expect(replayedSecret.status()).toBe(409);

  const damagedResponse = realVerdict();
  await page.reload();
  const rejected = await (await damagedResponse).json();
  expect(rejected.record_id).toBe(metadata.record_id);
  expect(rejected.cryptographic_signature).toBe("invalid");
  expect(rejected.report_authentication).toBe("invalid");
  expect(rejected.reason_codes).toContain("record_signature_invalid");
  expect(rejected.public_document).toBeNull();
  await expect(page.getByTestId("public-decision-unavailable")).toContainText(
    "record_signature_invalid",
  );
  await expect(
    page.getByText("Verification record authenticated", { exact: true }),
  ).toHaveCount(0);
  await expect(page.getByRole("heading", { name: metadata.title })).toHaveCount(
    0,
  );

  const crashed = await page.request.post(crashUrl, {
    headers: { "x-policyos-fixture-crash-token": access.crash_token },
    maxRedirects: 0,
  });
  expect(crashed.ok()).toBeTruthy();
  const crashReceipt = (await crashed.json()) as {
    ok: boolean;
    action: string;
    record_id: string;
  };
  expect(crashReceipt).toEqual({
    ok: true,
    action: "crash",
    record_id: metadata.record_id,
  });

  const recoveryPath = path.join(
    fixtureRoot,
    "signature-recovery-" + metadata.record_id + ".json",
  );
  let recovery: {
    restored: boolean;
    sha256: string;
    byte_size: number;
    mode: number;
    record_blob_unchanged: boolean;
    record_blob_sha256: string;
    record_blob_byte_size: number;
    controller_exit_code: number;
  } | null = null;
  const recoveryDeadline = Date.now() + 5_000;
  while (Date.now() < recoveryDeadline) {
    try {
      recovery = JSON.parse(
        await readFile(recoveryPath, "utf8"),
      ) as typeof recovery;
      break;
    } catch {
      await delay(50);
    }
  }
  expect(recovery).not.toBeNull();
  expect(recovery?.restored).toBe(true);
  expect(recovery?.sha256).toBe(metadata.record_signature_sha256);
  expect(recovery?.byte_size).toBe(metadata.record_signature_byte_size);
  expect(recovery?.mode).toBe(metadata.record_signature_mode);
  expect(recovery?.record_blob_unchanged).toBe(true);
  expect(recovery?.record_blob_sha256).toBe(metadata.record_blob_sha256);
  expect(recovery?.record_blob_byte_size).toBe(metadata.record_blob_byte_size);
  expect(recovery?.controller_exit_code).toBe(23);

  const restoredResponse = realVerdict();
  await page.reload();
  const restored = await (await restoredResponse).json();
  expect(restored.cryptographic_signature).toBe("valid");
  expect(restored.report_authentication).toBe("verified");
  expect(restored.promoted_record).toBeNull();
  await expect(
    page.getByText("Verification record authenticated", { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: metadata.title }),
  ).toBeVisible();
});
