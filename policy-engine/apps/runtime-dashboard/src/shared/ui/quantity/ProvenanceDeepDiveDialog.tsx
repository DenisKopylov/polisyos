import { ExternalLink } from "lucide-react";
import { Link } from "react-router-dom";

import { useI18n } from "@/shared/i18n/LocaleProvider";
import {
  artifactManifestProfileKey,
  evidenceArtifactRefKey,
} from "@/shared/lib/domain/evidence";
import { readExplicitInstant } from "@/shared/lib/domain/temporal";
import { buildSearchHref } from "@/shared/lib/searchParams";
import { cn } from "@/shared/lib/utils";
import { exportJson } from "@/shared/ui/dataExport";
import {
  Button,
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@polisyos/atlas-ui";

import type {
  LineageGraphNode,
  LineageGraphView,
  ProfileBindingContext,
  ProfileBindingStatus,
  QuantityValue,
  TemporalRef,
} from "./quantity.types";
import {
  quantityHasExactProfileTrust,
  sameProfileBindingContext,
  selectedArtifactRef,
} from "./useLineageBatch";

type ProvenanceDeepDiveDialogProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  quantity: QuantityValue;
  lineage?: LineageGraphView | null;
  temporalScope?: TemporalRef | null;
  profileBindingContext?: ProfileBindingContext | null;
  profileBindingStatus?: ProfileBindingStatus;
};

export function ProvenanceDeepDiveDialog({
  open,
  onOpenChange,
  quantity,
  lineage,
  temporalScope,
  profileBindingContext,
  profileBindingStatus,
}: ProvenanceDeepDiveDialogProps) {
  const { t } = useI18n();
  const graph = lineage ?? lineageFromQuantity(quantity);
  const boundProfileContext =
    profileBindingContext !== undefined
      ? profileBindingContext
      : (quantity.profile_binding_context ?? null);
  const rawSources = graph.nodes?.filter(isRawSourceNode) ?? [];
  const requiresSelectedProfile =
    profileBindingStatus !== undefined ||
    quantity.profile_binding_status !== undefined ||
    boundProfileContext !== null;
  const exactSourceAvailable =
    !requiresSelectedProfile ||
    (boundProfileContext !== null &&
      (profileBindingStatus ?? quantity.profile_binding_status) !==
        "not_established");
  const selectedAudit = selectedLineageAudit(quantity, profileBindingContext);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        className="max-h-[86vh] max-w-4xl overflow-y-auto"
        closeLabel={t("common.close")}
      >
        <DialogHeader>
          <DialogTitle>{t("shared.ui.quantity.deepDive.title")}</DialogTitle>
          <DialogDescription>
            {t("shared.ui.quantity.deepDive.description", {
              metric: quantity.metric_id ?? quantity.label ?? graph.id,
            })}
          </DialogDescription>
        </DialogHeader>

        <section className="grid gap-3 md:grid-cols-[minmax(0,1fr)_220px]">
          <div className="border-border rounded-md border">
            <div className="border-border bg-muted/30 grid grid-cols-[minmax(0,1fr)_minmax(0,0.75fr)_minmax(0,1.5fr)] gap-2 border-b px-3 py-2 text-xs font-semibold">
              <span>{t("shared.ui.quantity.deepDive.node")}</span>
              <span>{t("shared.ui.quantity.deepDive.kind")}</span>
              <span>{t("shared.ui.quantity.deepDive.timestamp")}</span>
            </div>
            <div className="divide-border divide-y">
              {(graph.nodes ?? []).map((node) => (
                <div
                  role="group"
                  aria-label={node.label}
                  key={artifactManifestProfileKey(
                    node.id,
                    node.manifest_profile_sha256,
                  )}
                  className="grid grid-cols-[minmax(0,1fr)_minmax(0,0.75fr)_minmax(0,1.5fr)] gap-2 px-3 py-2 text-xs"
                >
                  <span className="min-w-0 truncate font-medium">
                    {node.label}
                  </span>
                  <span className="text-muted truncate">{node.kind}</span>
                  <span className="text-muted break-all">
                    {readExplicitInstant(node.timestamp) ?? t("common.unknown")}
                  </span>
                </div>
              ))}
              {(graph.nodes ?? []).length ===
              /* policyos-quantity: layout */ 0 ? (
                <p className="text-muted p-3 text-sm">
                  {t("shared.ui.quantity.deepDive.emptyGraph")}
                </p>
              ) : null}
            </div>
          </div>

          <aside className="space-y-3">
            <InfoBlock
              title={t("shared.ui.quantity.deepDive.verification")}
              value={graph.status}
            />
            <InfoBlock
              title={t("shared.ui.quantity.deepDive.freshness")}
              value={graph.freshness}
            />
            <InfoBlock
              title={t("shared.ui.quantity.deepDive.hash")}
              value={graph.hash ?? t("common.unavailable")}
            />
          </aside>
        </section>

        {boundProfileContext ? (
          <section
            className="space-y-2"
            data-testid="provenance-profile-context"
          >
            <h3 className="text-sm font-semibold">
              {t("shared.ui.trustView.selectedProfile")}
            </h3>
            <dl className="grid grid-cols-[8rem_minmax(0,1fr)] gap-x-3 gap-y-2 text-xs">
              <dt className="text-muted-foreground">
                {t("shared.ui.trustView.profileBindingStatus")}
              </dt>
              <dd data-testid="provenance-profile-binding-status">
                {boundProfileContext.status}
              </dd>
              <dt className="text-muted-foreground">
                {t("shared.ui.trustView.profileLineage")}
              </dt>
              <dd data-testid="provenance-profile-lineage">
                {boundProfileContext.lineageId}
              </dd>
              <dt className="text-muted-foreground">
                {t("shared.ui.trustView.selectedArtifact")}
              </dt>
              <dd
                className="min-w-0 break-all"
                data-testid="provenance-profile-selected-artifact-ref"
              >
                {JSON.stringify(boundProfileContext.selectedArtifactRef)}
              </dd>
              <dt className="text-muted-foreground">
                {t("shared.ui.trustView.profileOrigin")}
              </dt>
              <dd data-testid="provenance-profile-origin">
                {boundProfileContext.origin}
              </dd>
              <dt className="text-muted-foreground">
                {t("shared.ui.trustView.sourceRun")}
              </dt>
              <dd data-testid="provenance-profile-source-run">
                {boundProfileContext.sourceRunId}
              </dd>
              <dt className="text-muted-foreground">
                {t("shared.ui.trustView.temporal")}
              </dt>
              <dd
                className="min-w-0 break-all"
                data-testid="provenance-profile-time"
              >
                {formatTemporalScope(boundProfileContext.temporalScope)}
              </dd>
            </dl>
          </section>
        ) : null}

        <section>
          <h3 className="text-sm font-semibold">
            {t("shared.ui.quantity.deepDive.rawSources")}
          </h3>
          <div className="mt-2 grid gap-2 sm:grid-cols-2">
            {rawSources.map((node) => (
              <RawSourceLink
                key={artifactManifestProfileKey(
                  node.id,
                  node.manifest_profile_sha256,
                )}
                node={node}
                allowLegacySource={!requiresSelectedProfile}
                allowExactSource={exactSourceAvailable}
              />
            ))}
            {rawSources.length === /* policyos-quantity: layout */ 0 ? (
              <p className="text-muted text-sm">
                {t("shared.ui.quantity.deepDive.noRawSources")}
              </p>
            ) : null}
          </div>
        </section>

        <section>
          <h3 className="text-sm font-semibold">
            {t("shared.ui.quantity.deepDive.exports")}
          </h3>
          <div className="mt-2 flex flex-wrap gap-2">
            {selectedAudit ? (
              <Button
                type="button"
                variant="outline"
                onClick={() =>
                  exportJson("selected-lineage-audit.json", selectedAudit)
                }
              >
                {t("common.exportJson")}
              </Button>
            ) : requiresSelectedProfile ? (
              <p className="text-muted text-sm" role="status">
                {t("common.unavailable")}
              </p>
            ) : (
              <>
                <ExportLink
                  href={withTemporalQuery(
                    graph.exports.openlineage,
                    temporalScope,
                  )}
                  label={t("shared.ui.quantity.deepDive.openlineage")}
                />
                <ExportLink
                  href={withTemporalQuery(graph.exports.prov, temporalScope)}
                  label={t("shared.ui.quantity.deepDive.prov")}
                />
              </>
            )}
          </div>
        </section>
      </DialogContent>
    </Dialog>
  );
}

function selectedLineageAudit(
  quantity: QuantityValue,
  currentBinding: ProfileBindingContext | null | undefined,
) {
  const quantityBinding = quantity.profile_binding_context;
  const verification = quantity.lineage.trust_metadata;
  if (
    !currentBinding ||
    !quantityBinding ||
    !verification ||
    !quantityHasExactProfileTrust(quantity) ||
    !sameProfileBindingContext(currentBinding, quantityBinding)
  ) {
    return null;
  }

  return {
    lineage_id: currentBinding.lineageId,
    selected_artifact_ref: currentBinding.selectedArtifactRef,
    source_run_id: currentBinding.sourceRunId,
    artifact_ref_provenance: currentBinding.origin,
    temporal_scope: currentBinding.temporalScope,
    profile_binding_status: currentBinding.status,
    reported_source_status: quantity.lineage.status,
    reported_source_freshness: quantity.lineage.freshness,
    lineage_verification: verification,
    estimate_disputed: quantity.uncertainty?.disputed ?? null,
    verification_scope: "selected_runtime_lineage",
    external_edition_verification: "not_established",
  };
}

function InfoBlock({ title, value }: { title: string; value: string }) {
  return (
    <div className="border-border rounded-md border p-3">
      <div className="text-muted text-xs font-semibold">{title}</div>
      <div className="mt-1 text-sm font-medium break-words">{value}</div>
    </div>
  );
}

function RawSourceLink({
  node,
  allowLegacySource,
  allowExactSource,
}: {
  node: LineageGraphNode;
  allowLegacySource: boolean;
  allowExactSource: boolean;
}) {
  const { t } = useI18n();
  const artifactId = artifactIdFromNode(node);
  const ref = allowExactSource
    ? selectedArtifactRef({
        artifact_id: node.id.replace(/^artifact:/u, ""),
        kind: node.kind,
        media_type: node.media_type,
        manifest_profile_sha256: node.manifest_profile_sha256,
      })
    : null;
  let href: string | null = null;
  let detail = t("pages.artifacts.bureaucratic.sourceLinkUnavailable");
  if (ref) {
    href = buildSearchHref(`/artifacts/${ref.artifact_id}`, {
      tab: "content",
      artifactRefKey: evidenceArtifactRefKey(ref),
    });
    detail = ref.manifest_profile_sha256;
  } else if (
    allowLegacySource &&
    artifactId &&
    node.manifest_profile_sha256 == null
  ) {
    href = `/artifacts/${artifactId}`;
    detail = t("common.lineageGraph.unqualifiedProfile");
  }
  const content = (
    <>
      <span className="min-w-0">
        <span className="block truncate">{node.label}</span>
        <span className="text-muted block text-xs break-all">{detail}</span>
      </span>
      {href ? (
        <ExternalLink className="size-3.5 shrink-0" aria-hidden="true" />
      ) : null}
    </>
  );
  const className =
    "border-border flex min-w-0 items-center gap-2 rounded-md border px-3 py-2 text-sm";

  return href ? (
    <Link
      className={cn(
        className,
        "hover:bg-muted/40 focus:ring-ring focus:ring-2 focus:outline-none",
      )}
      to={href}
    >
      {content}
    </Link>
  ) : (
    <div className={className}>{content}</div>
  );
}

function ExportLink({ href, label }: { href: string; label: string }) {
  return (
    <a
      className={cn(
        "border-border hover:bg-muted/40 focus:ring-ring inline-flex items-center gap-2 rounded-md border px-3 py-2 text-sm font-medium focus:ring-2 focus:outline-none",
        !href && "pointer-events-none opacity-50",
      )}
      href={href || "#"}
    >
      {label}
      <ExternalLink className="size-3.5" aria-hidden="true" />
    </a>
  );
}

function lineageFromQuantity(quantity: QuantityValue): LineageGraphView {
  return {
    id: quantity.lineage.id,
    status: quantity.lineage.status,
    freshness: quantity.lineage.freshness,
    compact_summary: quantity.lineage.compact_summary ?? [],
    nodes: [],
    edges: [],
    exports: {
      openlineage: "",
      prov: "",
    },
    metadata: quantity.lineage.summary ?? {},
  };
}

function isRawSourceNode(node: LineageGraphNode) {
  const kind = node.kind.toLowerCase();
  return (
    kind.includes("source") ||
    kind.includes("dataset") ||
    kind === "fabric.data_snapshot" ||
    kind.includes("artifact")
  );
}

function artifactIdFromNode(node: LineageGraphNode) {
  const metadataArtifactId = node.metadata?.artifact_id;
  if (typeof metadataArtifactId === "string") {
    return metadataArtifactId;
  }
  if (node.id.startsWith("artifact:")) {
    return node.id.slice("artifact:".length);
  }
  if (node.id.startsWith("sha256:")) {
    return node.id;
  }
  return null;
}

function withTemporalQuery(
  href: string,
  temporalScope: TemporalRef | null | undefined,
) {
  if (!href) {
    return "";
  }
  const query = new URLSearchParams();
  Object.entries(temporalScope ?? {}).forEach(([key, value]) => {
    if (!value) {
      return;
    }
    if (key === "valid_at" || key === "tx_at") {
      const instant = new Date(value);
      if (!Number.isNaN(instant.getTime())) {
        query.set(key, instant.toISOString());
      }
      return;
    }
    query.set(key, value);
  });
  const suffix = query.toString();
  if (!suffix) {
    return href;
  }
  return `${href}${href.includes("?") ? "&" : "?"}${suffix}`;
}

function formatTemporalScope(value: TemporalRef | null): string {
  if (value === null) return "null";
  return JSON.stringify({
    valid_at: value.valid_at ?? null,
    tx_at: value.tx_at ?? null,
    branch: value.branch ?? null,
    snapshot_id: value.snapshot_id ?? null,
    scenario_id: value.scenario_id ?? null,
  });
}
