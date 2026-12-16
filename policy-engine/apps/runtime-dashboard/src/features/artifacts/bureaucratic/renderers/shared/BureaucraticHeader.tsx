import { useOptionalI18n } from "@/shared/i18n/LocaleProvider";
import { fromApiTemporalScope } from "@/shared/lib/domain/temporal";
import { TimeSemanticsLabel } from "@/shared/ui/temporal/TimeSemanticsLabel";

import {
  bureaucraticEpochSemantics,
  type BureaucraticDocumentAST,
} from "../../ast/bureaucratic-document-ast";
import { BureaucraticTemplateBadge } from "../../BureaucraticTemplateBadge";
import { BureaucraticWatermark } from "./BureaucraticWatermark";

type BureaucraticHeaderProps = {
  document: BureaucraticDocumentAST;
};

export function BureaucraticHeader({ document }: BureaucraticHeaderProps) {
  const { t } = useOptionalI18n();
  const selectedScope = fromApiTemporalScope(document.temporal_scope);
  const rawProfile = document.metadata?.source_manifest_profile_sha256;
  const exactProfile =
    typeof rawProfile === "string" && /^sha256:[0-9a-f]{64}$/u.test(rawProfile)
      ? rawProfile
      : null;
  const profileRaw = typeof rawProfile === "string" ? rawProfile : "";
  return (
    <header className="space-y-4 border-b border-black/30 pb-4 print:break-after-avoid">
      <BureaucraticWatermark
        documentStatus={document.status}
        watermark={document.watermark}
      />
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <p className="text-muted text-xs uppercase">
            {document.status === "draft"
              ? t("pages.artifacts.bureaucratic.draftArtifact")
              : t(
                  "pages.artifacts.bureaucratic.documentStatus." +
                    document.status,
                )}
          </p>
          <h1 className="mt-1 max-w-3xl text-2xl leading-tight font-semibold">
            {document.title}
          </h1>
        </div>
        <BureaucraticTemplateBadge template={document.template} />
      </div>
      <dl className="grid gap-2 text-xs md:grid-cols-5">
        <div>
          <dt className="text-muted uppercase">
            {t("pages.artifacts.bureaucratic.packet")}
          </dt>
          <dd className="font-mono break-all">{document.packet_id}</dd>
        </div>
        <div>
          <dt className="text-muted uppercase">
            {t("pages.artifacts.bureaucratic.packetHash")}
          </dt>
          <dd className="font-mono break-all">{document.packet_hash}</dd>
        </div>
        <div>
          <dt className="text-muted uppercase">
            {t("pages.artifacts.bureaucratic.rendered")}
          </dt>
          <dd>{new Date(document.render_timestamp).toLocaleString()}</dd>
        </div>
        <div>
          <dt className="text-muted uppercase">
            {t("pages.artifacts.bureaucratic.status")}
          </dt>
          <dd data-raw-status={document.status}>
            {t(
              "pages.artifacts.bureaucratic.documentStatus." + document.status,
            )}
          </dd>
        </div>
        <div>
          <dt className="text-muted uppercase">
            {t("pages.artifacts.bureaucratic.manifestProfile")}
          </dt>
          <dd
            className="font-mono break-all"
            data-profile-state={exactProfile ? "reported" : "not_established"}
            data-profile-raw={profileRaw}
          >
            {exactProfile ?? (
              <>
                {t(
                  "pages.artifacts.bureaucratic.manifestProfileNotEstablished",
                )}
                {profileRaw ? " · " + profileRaw : ""}
              </>
            )}
          </dd>
        </div>
      </dl>
      <TimeSemanticsLabel
        epochSemantics={bureaucraticEpochSemantics(document)}
        txAt={selectedScope?.txAt}
        validAt={selectedScope?.validAt}
      />
    </header>
  );
}
