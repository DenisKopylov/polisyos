import { type SubmitEvent, useEffect, useRef, useState } from "react";

import { runtimeApiClient } from "@/api/client";
import {
  readInArtifactScope,
  type useArtifactReadScope,
} from "@/api/hooks/useArtifactReadScope";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { exportCapturedResponseBytes } from "@/shared/ui/dataExport";
import { Button, Input } from "@polisyos/atlas-ui";

const grantSelector = /^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$/u;

type TemporaryArtifactDownloadProps = {
  artifactId: string;
  profile: string;
  scope: NonNullable<ReturnType<typeof useArtifactReadScope>>;
};

/** Download exact protected bytes for the current authenticated recipient. */
export function TemporaryArtifactDownload({
  artifactId,
  profile,
  scope,
}: TemporaryArtifactDownloadProps) {
  const { t } = useI18n();
  const pending = useRef<AbortController | null>(null);
  const [status, setStatus] = useState<"ready" | "pending" | "error">("ready");

  useEffect(() => () => pending.current?.abort(), []);

  async function download(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending.current) return;
    const values = new FormData(event.currentTarget);
    const grant = values.get("grant");
    const purpose = values.get("purpose");
    if (
      typeof grant !== "string" ||
      typeof purpose !== "string" ||
      !grantSelector.test(grant) ||
      !grantSelector.test(purpose)
    ) {
      setStatus("error");
      return;
    }
    const controller = new AbortController();
    pending.current = controller;
    setStatus("pending");
    try {
      const bytes = await readInArtifactScope(scope, async () => {
        const { data, response } = await runtimeApiClient.GET(
          "/api/v1/artifacts/{artifact_id}/download",
          {
            params: {
              query: { manifest_profile_sha256: profile },
              header: {
                "X-PolicyOS-Artifact-Grant": grant,
                "X-PolicyOS-Artifact-Purpose": purpose,
              },
              path: { artifact_id: artifactId },
            },
            parseAs: "arrayBuffer",
            signal: controller.signal,
            cache: "no-store",
          },
        );
        if (response.status !== 200 || !data) {
          throw new Error("Temporary artifact download refused");
        }
        const digest = await crypto.subtle.digest("SHA-256", data);
        const hash = [...new Uint8Array(digest)]
          .map((byte) => byte.toString(16).padStart(2, "0"))
          .join("");
        if (`sha256:${hash}` !== artifactId) {
          throw new Error(
            "Temporary artifact bytes do not match the selection",
          );
        }
        return new Uint8Array(data);
      });
      controller.signal.throwIfAborted();
      exportCapturedResponseBytes(`artifact-${artifactId.slice(7)}`, bytes);
      setStatus("ready");
    } catch {
      if (!controller.signal.aborted) setStatus("error");
    } finally {
      pending.current = null;
    }
  }

  return (
    <form autoComplete="off" className="space-y-3" onSubmit={download}>
      <label className="block text-sm">
        {t("pages.artifacts.temporaryGrant")}
        <Input name="grant" required maxLength={128} />
      </label>
      <label className="block text-sm">
        {t("pages.artifacts.temporaryPurpose")}
        <Input name="purpose" required maxLength={128} />
      </label>
      <Button type="submit" disabled={status === "pending"}>
        {t("pages.artifacts.temporaryDownload")}
      </Button>
      {status === "error" ? (
        <p role="alert">{t("pages.artifacts.temporaryDownloadRefused")}</p>
      ) : null}
    </form>
  );
}
