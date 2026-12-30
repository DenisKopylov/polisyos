import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useParams, useSearchParams } from "react-router-dom";

import {
  isCandidateCausalArtifactView,
  isExactDecisionPacketRef,
  useArtifactContent,
  useTechnicalInspection,
} from "@/api/hooks/useArtifactContent";
import { useArtifactLineage } from "@/api/hooks/useArtifactLineage";
import { useArtifactManifest } from "@/api/hooks/useArtifactManifest";
import {
  scopedArtifactReadKey,
  useArtifactReadScope,
} from "@/api/hooks/useArtifactReadScope";
import { useArtifactSchema } from "@/api/hooks/useArtifactSchema";
import { isRuntimeApiRequestError } from "@/api/http";
import { queryKeys } from "@/api/queryKeys";
import { artifactInspectorIntakeSchema } from "@/api/validators";
import { useAuthz } from "@/app/authz/AuthzProvider";
import {
  ARTIFACT_TABS,
  buildArtifactHref,
  type ArtifactTab,
  type ArtifactView,
  parseArtifactReferenceSelection,
  parseArtifactSearchParams,
  parseTechnicalInspection,
  type InspectionSelection,
} from "@/features/artifacts/domain/searchParams";
import { resolveArtifactPreviewPayload } from "@/features/artifacts/domain/typedPreview";
import {
  getArtifactViewerDescriptor,
  renderArtifactViewer,
} from "@/features/artifacts/components/ArtifactViewerRegistry";
import DistributionalHistogramPreview from "@/features/artifacts/components/simulation/DistributionalHistogramPreview";
import { PolicyBundleView } from "@/features/artifacts/components/PolicyBundleView";
import { ProfileComparisonView } from "@/features/artifacts/components/ProfileComparisonView";
import { TemporaryArtifactDownload } from "@/features/artifacts/components/TemporaryArtifactDownload";
import { MigrationHistorySummary } from "@/features/artifacts/components/MigrationHistorySummary";
import { BureaucraticArtifactView } from "@/features/artifacts/bureaucratic/BureaucraticArtifactView";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import {
  artifactRefMatchesResolvedView,
  ArtifactViewMismatchError,
  evidenceArtifactRefKey,
  sameResolvedArtifactView,
} from "@/shared/lib/domain/evidence";
import { readExplicitInstant } from "@/shared/lib/domain/temporal";
import { formatBytes } from "@/shared/lib/utils";
import {
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import { Card, EmptyState } from "@polisyos/atlas-ui";
import { LocalizedJsonPreview } from "@/shared/ui/LocalizedJsonPreview";
import { ApiErrorAlert, LineageGraph } from "@/shared/ui";

const PREVIEW_LIMITS = [64 * 1024, 256 * 1024, 1024 * 1024, 2_000_000] as const;
const HISTOGRAM_PROFILE_SHA256 = /^sha256:[0-9a-f]{64}$/u;
const METADATA_ONLY_ARTIFACT_KINDS = new Set<string>([
  "runtime.migration_receipt",
  "runtime.migration_document.target",
  "fabric.record_session",
]);

function isMetadataOnlyArtifactKind(kind: string | null | undefined): boolean {
  return typeof kind === "string" && METADATA_ONLY_ARTIFACT_KINDS.has(kind);
}

function nextPreviewLimit(current: number): number | null {
  for (const limit of PREVIEW_LIMITS) {
    if (limit > current) {
      return limit;
    }
  }
  return null;
}

function InspectionRefused() {
  const { t } = useI18n();
  return (
    <Card>
      <p role="alert" data-testid="technical-inspection-refused">
        {t("pages.artifacts.inspectionUnavailable")}
      </p>
    </Card>
  );
}

function TechnicalInspection({
  selection,
}: {
  selection: InspectionSelection;
}) {
  const { t } = useI18n();
  const { subject, evidenceId, evidenceProfile } = selection;
  const read = useTechnicalInspection(
    subject,
    { evidenceId, evidenceProfile },
    PREVIEW_LIMITS[0],
  );
  if (read.status === "refused") return <InspectionRefused />;
  if (read.status === "loading")
    return <Card>{t("pages.artifacts.loadingContent")}</Card>;

  return (
    <Card>
      <section className="space-y-3" data-testid="technical-inspection">
        <h1 className="text-xl font-semibold">
          {t("pages.artifacts.technicalInspection")}
        </h1>
        <p>{t("pages.artifacts.inspectionScope")}</p>
        <dl className="space-y-2 text-sm">
          <dt className="font-semibold">
            {t("pages.artifacts.inspectionSubject")}
          </dt>
          <dd className="font-mono break-all">
            {subject.artifact_id}
            <br />
            {subject.manifest_profile_sha256}
          </dd>
          <dt className="font-semibold">
            {t("pages.artifacts.inspectionEvidence")}
          </dt>
          <dd className="font-mono break-all">
            {evidenceId}
            <br />
            {evidenceProfile}
          </dd>
        </dl>
        <LocalizedJsonPreview data={read.preview} />
      </section>
    </Card>
  );
}

export default function ArtifactInspector() {
  const { artifactId } = useParams();
  const [params] = useSearchParams();
  const selection = parseTechnicalInspection(params, artifactId);
  if (selection === "invalid") return <InspectionRefused />;
  if (selection)
    return (
      <TechnicalInspection
        key={JSON.stringify(selection)}
        selection={selection}
      />
    );
  return <StandardArtifactInspector />;
}

function StandardArtifactInspector() {
  const { t, label } = useI18n();
  const authz = useAuthz();
  const queryClient = useQueryClient();
  const { artifactId } = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  const [previewLimit, setPreviewLimit] = useState<number>(PREVIEW_LIMITS[0]);
  const referenceSelection = parseArtifactReferenceSelection(
    searchParams,
    artifactId,
  );
  const invalidReferenceSelection = referenceSelection.kind === "invalid";
  const expectedRef = invalidReferenceSelection
    ? undefined
    : referenceSelection.ref;
  const readScope = useArtifactReadScope();
  const temporaryRecipient = readScope?.permissions.includes(
    "artifacts.temporary_read",
  );
  const manifestProfileSha256 = expectedRef?.manifest_profile_sha256 ?? null;
  const queryArtifact = temporaryRecipient ? undefined : expectedRef;
  const selectedRefKey = expectedRef
    ? evidenceArtifactRefKey(expectedRef)
    : null;
  const selectedArtifactId = queryArtifact?.artifact_id ?? null;
  const selectedArtifactKind = expectedRef?.kind ?? null;
  const selectedArtifactMediaType = expectedRef?.media_type ?? null;
  const selectedArtifactProfile = expectedRef?.manifest_profile_sha256 ?? null;
  const selectedHistogramRef = useMemo(() => {
    if (
      selectedArtifactId === null ||
      selectedArtifactKind !== "ir.discrete_distribution_summary" ||
      selectedArtifactMediaType !== "application/json" ||
      selectedArtifactProfile === null ||
      !HISTOGRAM_PROFILE_SHA256.test(selectedArtifactProfile)
    ) {
      return null;
    }
    return {
      artifact_id: selectedArtifactId,
      kind: selectedArtifactKind,
      media_type: selectedArtifactMediaType,
      manifest_profile_sha256: selectedArtifactProfile,
    };
  }, [
    selectedArtifactId,
    selectedArtifactKind,
    selectedArtifactMediaType,
    selectedArtifactProfile,
  ]);
  const authzUser = authz.user;
  const histogramScopeKey =
    selectedHistogramRef && readScope?.cellId
      ? JSON.stringify({ artifactRef: selectedRefKey, readScope })
      : null;
  const latestHistogramScope = useRef<{
    key: string | null;
    user: typeof authz.user;
  }>({ key: null, user: undefined });
  useLayoutEffect(() => {
    latestHistogramScope.current = { key: histogramScopeKey, user: authzUser };
  }, [authzUser, histogramScopeKey]);
  const [freshHistogramRead, setFreshHistogramRead] = useState<{
    contentDataUpdatedAt: number;
    manifestAllowed: boolean;
    manifestDataUpdatedAt: number;
    scopeKey: string;
    user: typeof authz.user;
  } | null>(null);

  const { tab: requestedTab, view: activeView } =
    parseArtifactSearchParams(searchParams);

  useEffect(() => {
    setPreviewLimit(PREVIEW_LIMITS[0]);
  }, [
    artifactId,
    expectedRef ? evidenceArtifactRefKey(expectedRef) : null,
    referenceSelection.kind,
  ]);

  const manifestQuery = useArtifactManifest(
    selectedHistogramRef && authz.status !== "ready"
      ? undefined
      : queryArtifact,
  );
  const manifestAuthorityMissing =
    isRuntimeApiRequestError(manifestQuery.error) &&
    manifestQuery.error.status === 409 &&
    manifestQuery.error.code === "authority_surface_admission_blocked";
  const isMetadataOnlyArtifact =
    isMetadataOnlyArtifactKind(expectedRef?.kind) ||
    (!manifestQuery.isError &&
      isMetadataOnlyArtifactKind(manifestQuery.data?.artifact.kind));
  const activeTab: ArtifactTab = isMetadataOnlyArtifact
    ? "lineage"
    : requestedTab;
  const selectedDecisionPacket = isExactDecisionPacketRef(expectedRef);
  const protectedPacket =
    selectedDecisionPacket &&
    queryArtifact &&
    manifestProfileSha256 &&
    readScope?.permissions.includes("runs.view") &&
    isRuntimeApiRequestError(manifestQuery.error) &&
    manifestQuery.error.status === 403 &&
    manifestQuery.error.code === "authorization_denied"
      ? {
          artifact_id: queryArtifact.artifact_id,
          kind: "scientist.decision_packet",
          media_type: "application/json",
          manifest_profile_sha256: manifestProfileSha256,
        }
      : null;
  const genericReadArtifact = protectedPacket ? undefined : queryArtifact;
  const contentQuery = useArtifactContent(genericReadArtifact, {
    enabled:
      activeTab === "content" &&
      selectedHistogramRef === null &&
      !temporaryRecipient &&
      !isMetadataOnlyArtifact &&
      ((!manifestQuery.isError && Boolean(manifestQuery.data?.artifact)) ||
        manifestAuthorityMissing ||
        Boolean(protectedPacket)),
    maxBytes: previewLimit,
    ...(selectedDecisionPacket && { candidateCausalPreview: "fallback" }),
  });
  const schemaQuery = useArtifactSchema(
    genericReadArtifact,
    activeTab === "schema" &&
      !temporaryRecipient &&
      !isMetadataOnlyArtifact &&
      !manifestQuery.isError &&
      Boolean(manifestQuery.data?.artifact),
  );
  const lineageQuery = useArtifactLineage(
    genericReadArtifact,
    activeTab === "lineage" &&
      !temporaryRecipient &&
      !manifestQuery.isError &&
      Boolean(manifestQuery.data?.artifact),
  );

  useEffect(() => {
    setFreshHistogramRead(null);
    if (
      activeTab !== "content" ||
      !selectedHistogramRef ||
      !histogramScopeKey ||
      !readScope
    ) {
      return;
    }

    let active = true;
    const queryKey = scopedArtifactReadKey(
      queryKeys.artifactContent(selectedHistogramRef, previewLimit),
      readScope,
    );
    const manifestQueryKey = scopedArtifactReadKey(
      queryKeys.artifactManifest(selectedHistogramRef),
      readScope,
    );
    void Promise.all([
      queryClient.cancelQueries({ queryKey, exact: true }),
      queryClient.cancelQueries({ queryKey: manifestQueryKey, exact: true }),
    ]).then(async () => {
      if (
        !active ||
        latestHistogramScope.current.key !== histogramScopeKey ||
        latestHistogramScope.current.user !== authzUser
      ) {
        return;
      }
      const [contentResult, manifestResult] = await Promise.all([
        contentQuery.refetch(),
        manifestQuery.refetch(),
      ]);
      if (
        !active ||
        latestHistogramScope.current.key !== histogramScopeKey ||
        latestHistogramScope.current.user !== authzUser ||
        contentResult.isError ||
        !contentResult.data ||
        !artifactRefMatchesResolvedView(
          selectedHistogramRef,
          contentResult.data.artifact,
        ) ||
        contentResult.data.artifact.kind !== "ir.discrete_distribution_summary"
      ) {
        return;
      }
      setFreshHistogramRead({
        contentDataUpdatedAt: contentResult.dataUpdatedAt,
        manifestAllowed: Boolean(
          !manifestResult.isError &&
          manifestResult.data &&
          artifactRefMatchesResolvedView(
            selectedHistogramRef,
            manifestResult.data.artifact,
          ),
        ),
        manifestDataUpdatedAt: manifestResult.dataUpdatedAt,
        scopeKey: histogramScopeKey,
        user: authzUser,
      });
    });

    return () => {
      active = false;
      void queryClient.cancelQueries({ queryKey, exact: true });
      void queryClient.cancelQueries({
        queryKey: manifestQueryKey,
        exact: true,
      });
    };
  }, [
    activeTab,
    authzUser,
    contentQuery.refetch,
    histogramScopeKey,
    manifestQuery.refetch,
    previewLimit,
    queryClient,
    readScope,
    selectedHistogramRef,
  ]);

  // A failed refetch can retain data from an earlier request.
  const manifestResponse = manifestQuery.isError
    ? undefined
    : manifestQuery.data?.artifact;
  const manifestReferenceMatches = Boolean(
    !invalidReferenceSelection &&
    expectedRef &&
    manifestResponse &&
    artifactRefMatchesResolvedView(expectedRef, manifestResponse),
  );
  const manifest = manifestReferenceMatches ? manifestResponse : undefined;

  const manifestSummary = useMemo(
    () => ({
      created: readExplicitInstant(manifest?.created_at) ?? t("common.unknown"),
      producer: manifest?.producer_component ?? "-",
      size: manifest ? formatBytes(manifest.byte_size) : "-",
      schema:
        manifest?.schema_name && manifest?.schema_version
          ? `${manifest.schema_name}@${manifest.schema_version}`
          : "-",
    }),
    [manifest, t],
  );

  function updateSearch(
    updates: Partial<{ tab: ArtifactTab; view: ArtifactView }>,
  ) {
    const next = new URLSearchParams(searchParams);
    if (updates.tab) {
      next.set("tab", updates.tab);
    }
    if (updates.view === "reading") {
      next.set("view", updates.view);
    } else if (updates.view === "default") {
      next.delete("view");
    }
    setSearchParams(next);
  }

  function selectTab(tab: ArtifactTab) {
    updateSearch({ tab });
  }

  function selectView(view: ArtifactView) {
    updateSearch({ view });
  }

  useEffect(() => {
    if (!isMetadataOnlyArtifact || searchParams.get("tab") === "lineage") {
      return;
    }
    const next = new URLSearchParams(searchParams);
    next.set("tab", "lineage");
    setSearchParams(next, { replace: true });
  }, [isMetadataOnlyArtifact, searchParams, setSearchParams]);

  if (!artifactId) {
    return <Card>{t("pages.artifacts.requiredArtifactId")}</Card>;
  }

  const contentResponse = contentQuery.data?.artifact;
  const contentIntakeMatches = Boolean(
    contentResponse &&
    manifestResponse &&
    artifactInspectorIntakeSchema.safeParse({
      manifest: manifestResponse,
      content: contentResponse,
    }).success,
  );
  const freshManifestForHistogram = Boolean(
    !selectedHistogramRef ||
    (histogramScopeKey &&
      freshHistogramRead?.scopeKey === histogramScopeKey &&
      freshHistogramRead.user === authzUser &&
      freshHistogramRead.manifestAllowed &&
      freshHistogramRead.manifestDataUpdatedAt ===
        manifestQuery.dataUpdatedAt &&
      !manifestQuery.isFetching &&
      !manifestQuery.isError),
  );
  const candidateCausalContent = isCandidateCausalArtifactView(contentResponse);
  const candidateCausalFresh = Boolean(
    selectedDecisionPacket &&
    readScope &&
    contentQuery.isFetchedAfterMount &&
    !contentQuery.isError &&
    !contentQuery.isFetching &&
    !contentQuery.isPaused &&
    !contentQuery.isPlaceholderData &&
    !manifestQuery.isFetching &&
    (manifestAuthorityMissing ||
      (manifestReferenceMatches && contentIntakeMatches)),
  );
  const isLiveExport =
    contentResponse?.kind === "scientist.decision_grade_export";
  const liveExportFresh = Boolean(
    isLiveExport &&
    readScope &&
    contentQuery.isFetchedAfterMount &&
    !contentQuery.isError &&
    !contentQuery.isFetching &&
    !contentQuery.isPaused &&
    !contentQuery.isPlaceholderData &&
    !manifestQuery.isFetching &&
    !manifestQuery.isError &&
    manifestReferenceMatches &&
    manifestResponse &&
    contentResponse &&
    sameResolvedArtifactView(manifestResponse, contentResponse) &&
    contentIntakeMatches,
  );
  const liveExportReadPending = Boolean(
    isLiveExport &&
    !contentQuery.isError &&
    (!contentQuery.isFetchedAfterMount ||
      contentQuery.isFetching ||
      contentQuery.isPaused ||
      contentQuery.isPlaceholderData),
  );
  const contentReferenceMatches = Boolean(
    !invalidReferenceSelection &&
    expectedRef &&
    contentResponse &&
    artifactRefMatchesResolvedView(expectedRef, contentResponse) &&
    (isLiveExport
      ? liveExportFresh
      : candidateCausalContent
        ? candidateCausalFresh
        : manifestResponse &&
          sameResolvedArtifactView(manifestResponse, contentResponse) &&
          contentIntakeMatches &&
          freshManifestForHistogram),
  );
  const content = contentReferenceMatches ? contentResponse : undefined;
  const migrationReceiptKind = "runtime.migration_receipt";
  const isMigrationReceipt =
    manifest?.kind === migrationReceiptKind ||
    contentResponse?.kind === migrationReceiptKind;
  const migrationHistory =
    manifest?.kind === migrationReceiptKind &&
    (!contentResponse || content?.kind === migrationReceiptKind)
      ? manifest.migration_history
      : null;
  const selectedCandidateView = Boolean(content && candidateCausalContent);
  const freshHistogram =
    selectedHistogramRef &&
    histogramScopeKey &&
    freshHistogramRead?.scopeKey === histogramScopeKey &&
    freshHistogramRead.user === authzUser &&
    freshHistogramRead.contentDataUpdatedAt === contentQuery.dataUpdatedAt &&
    !contentQuery.isFetching &&
    !contentQuery.isError &&
    contentResponse &&
    artifactRefMatchesResolvedView(selectedHistogramRef, contentResponse) &&
    contentResponse.kind === "ir.discrete_distribution_summary" &&
    (!manifestResponse || manifestReferenceMatches)
      ? contentResponse.distributional_histogram
      : undefined;
  const contentHasDecisionQuantity = Boolean(
    activeTab === "content" &&
    !contentQuery.isLoading &&
    !contentQuery.isError &&
    content &&
    (content.kind === "ir.causal_effect_report" ||
      content.kind === "scientist.evaluator_report"),
  );
  const schemaResponse = schemaQuery.data?.schema;
  const schemaIntakeMatches = Boolean(
    schemaResponse &&
    manifestResponse &&
    artifactInspectorIntakeSchema.safeParse({
      manifest: manifestResponse,
      schema: schemaResponse,
    }).success,
  );
  const schemaReferenceMatches = Boolean(
    !invalidReferenceSelection &&
    expectedRef &&
    schemaResponse &&
    artifactRefMatchesResolvedView(expectedRef, schemaResponse) &&
    manifestResponse &&
    sameResolvedArtifactView(manifestResponse, schemaResponse) &&
    schemaIntakeMatches,
  );
  const schemaView = schemaReferenceMatches ? schemaResponse : undefined;
  const lineageResponse = lineageQuery.data?.lineage;
  const lineageReferenceMatches = Boolean(
    !invalidReferenceSelection &&
    expectedRef &&
    manifestResponse &&
    (lineageResponse?.root_artifact_refs ?? []).some(
      (ref) =>
        artifactRefMatchesResolvedView(expectedRef, ref) &&
        sameResolvedArtifactView(manifestResponse, ref),
    ),
  );
  const lineageView = lineageReferenceMatches ? lineageResponse : undefined;
  const migrationSourceArtifactId =
    isMigrationReceipt &&
    typeof migrationHistory?.source_ref?.artifact_id === "string"
      ? migrationHistory.source_ref.artifact_id
      : null;
  const lineageGraphNodes = (lineageView?.nodes ?? []).filter(
    (node) => node.artifact_id !== migrationSourceArtifactId,
  );
  const lineageGraphEdges = (lineageView?.edges ?? []).filter(
    (edge) =>
      edge.parent_artifact_id !== migrationSourceArtifactId &&
      edge.child_artifact_id !== migrationSourceArtifactId,
  );
  const lineageGraphRootIds = (lineageView?.root_artifact_ids ?? []).filter(
    (artifactId) => artifactId !== migrationSourceArtifactId,
  );
  const lineageGraphRootRefs = (lineageView?.root_artifact_refs ?? []).filter(
    (ref) => ref.artifact_id !== migrationSourceArtifactId,
  );
  const canLoadMore = content
    ? Boolean(content.truncated && nextPreviewLimit(previewLimit) !== null)
    : false;
  const resolvedPreview = resolveArtifactPreviewPayload(content);
  const viewerDescriptor =
    content && !isMetadataOnlyArtifact
      ? getArtifactViewerDescriptor({
          kind: content.kind,
          preview: resolvedPreview,
        })
      : null;

  if (
    readScope &&
    temporaryRecipient &&
    isMetadataOnlyArtifactKind(expectedRef?.kind)
  ) {
    return (
      <Card>
        <p role="status" data-testid="artifact-temporary-metadata-restricted">
          {t("pages.artifacts.metadataOnlyTemporaryRestricted")}
        </p>
      </Card>
    );
  }

  if (readScope && temporaryRecipient) {
    const exactRef =
      expectedRef &&
      /^sha256:[0-9a-f]{64}$/u.test(expectedRef.artifact_id) &&
      manifestProfileSha256 !== null &&
      /^sha256:[0-9a-f]{64}$/u.test(manifestProfileSha256);
    return (
      <Card>
        <h2 className="mb-3 text-xl font-semibold">
          {t("pages.artifacts.temporaryDownload")}
        </h2>
        {exactRef ? (
          <TemporaryArtifactDownload
            key={JSON.stringify([
              readScope,
              expectedRef,
              manifestProfileSha256,
            ])}
            artifactId={expectedRef.artifact_id}
            profile={manifestProfileSha256}
            scope={readScope}
          />
        ) : (
          <p role="alert">{t("pages.artifacts.temporarySelectionRequired")}</p>
        )}
      </Card>
    );
  }

  if (protectedPacket) {
    return (
      <div className="space-y-4" data-testid="artifact-page">
        <p
          className="text-muted font-mono text-xs [overflow-wrap:anywhere]"
          data-testid="artifact-reference-selection"
        >
          {t("pages.artifacts.requestedReference")}:{" "}
          {evidenceArtifactRefKey(protectedPacket)}
        </p>
        <PolicyBundleView packet={protectedPacket} />
      </div>
    );
  }

  return (
    <div className="space-y-4" data-testid="artifact-page">
      <Card>
        <h2 className="mb-2 text-xl font-semibold">
          {t("pages.artifacts.title")}
        </h2>
        <p className="mb-3 font-mono text-xs">{artifactId}</p>
        <p
          className="text-muted mb-3 font-mono text-xs"
          data-testid="artifact-reference-selection"
        >
          {t("pages.artifacts.requestedReference")}:{" "}
          {invalidReferenceSelection
            ? t("pages.artifacts.profileInvalidSelection")
            : expectedRef?.kind || expectedRef?.media_type
              ? evidenceArtifactRefKey(expectedRef)
              : (manifestProfileSha256 ??
                t("pages.artifacts.profileUnqualified"))}
        </p>
        <p
          className="text-muted mb-3 font-mono text-xs"
          data-testid="artifact-resolved-profile"
        >
          {t("pages.artifacts.resolvedManifestProfile")}:{" "}
          {manifest || selectedCandidateView
            ? (manifest?.manifest_profile_sha256 ??
              content?.manifest_profile_sha256 ??
              t("pages.artifacts.profileUnqualified"))
            : t(
                manifestQuery.isLoading
                  ? "common.loading"
                  : "common.unavailable",
              )}
        </p>

        {invalidReferenceSelection ? (
          <p role="alert" data-testid="artifact-profile-invalid-selection">
            {t("pages.artifacts.profileInvalidSelection")}
          </p>
        ) : null}

        {manifestQuery.error instanceof ArtifactViewMismatchError ||
        (manifestResponse && !manifestReferenceMatches) ? (
          <p role="alert" data-testid="artifact-profile-mismatch-manifest">
            {t("pages.artifacts.profileMismatch")}
          </p>
        ) : null}
        {manifestQuery.isLoading ? (
          <p className="text-muted text-sm">
            {t("pages.artifacts.loadingManifest")}
          </p>
        ) : null}
        {manifestQuery.isError && !selectedCandidateView ? (
          <ApiErrorAlert
            title={t("pages.artifacts.loadManifestError")}
            error={manifestQuery.error}
          />
        ) : null}

        {manifest ? (
          <dl className="grid grid-cols-1 gap-3 text-sm md:grid-cols-2 lg:grid-cols-5">
            <div>
              <dt className="text-muted">{t("pages.artifacts.fields.kind")}</dt>
              <dd>
                {label("artifactKinds", manifest.kind, manifest.kind || "-")}
              </dd>
            </div>
            <div
              data-testid={
                contentHasDecisionQuantity
                  ? "artifact-quantity-epoch-nonreceipt"
                  : undefined
              }
              data-artifact-id={
                contentHasDecisionQuantity ? manifest.artifact_id : undefined
              }
              data-manifest-profile-sha256={
                contentHasDecisionQuantity
                  ? (manifest.manifest_profile_sha256 ?? undefined)
                  : undefined
              }
            >
              <dt className="text-muted">
                {t("pages.artifacts.fields.created")}
              </dt>
              <dd>
                {manifestSummary.created}
                {contentHasDecisionQuantity ? (
                  <TimeSemanticsLabel
                    className="mt-2"
                    epochSemantics={epochNonreceipt()}
                  />
                ) : null}
              </dd>
            </div>
            <div>
              <dt className="text-muted">{t("pages.artifacts.fields.size")}</dt>
              <dd>{manifestSummary.size}</dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.artifacts.fields.producer")}
              </dt>
              <dd>{manifestSummary.producer}</dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.artifacts.fields.schema")}
              </dt>
              <dd className="font-mono text-xs">{manifestSummary.schema}</dd>
            </div>
          </dl>
        ) : null}
      </Card>

      {isMigrationReceipt ? (
        <MigrationHistorySummary history={migrationHistory} />
      ) : null}

      {manifest?.kind === "scientist.decision_packet" &&
      manifest.inputs?.some(
        (input) => input.role === "artifact.policy_output_bundle_ref",
      ) &&
      manifestProfileSha256 &&
      manifest.manifest_profile_sha256 === manifestProfileSha256 ? (
        <PolicyBundleView
          packet={{
            artifact_id: manifest.artifact_id,
            kind: manifest.kind,
            media_type: manifest.media_type,
            manifest_profile_sha256: manifestProfileSha256,
          }}
        />
      ) : null}

      <Card>
        <div className="mb-4 flex gap-2">
          {(isMetadataOnlyArtifact
            ? (["lineage"] as const)
            : ARTIFACT_TABS
          ).map((tab) => (
            <button
              key={tab}
              type="button"
              onClick={() => selectTab(tab)}
              className={
                activeTab === tab
                  ? "border-text/20 bg-text rounded-lg border px-3 py-2 text-sm font-semibold text-white"
                  : "border-line bg-panel rounded-lg border px-3 py-2 text-sm font-semibold"
              }
            >
              {t(`pages.artifacts.${tab}`)}
            </button>
          ))}
        </div>

        {activeTab === "content" ? (
          <div className="space-y-3">
            {contentQuery.isLoading ? (
              <p className="text-muted text-sm">
                {t("pages.artifacts.loadingContent")}
              </p>
            ) : null}
            {contentQuery.isError ? (
              <ApiErrorAlert
                title={t("pages.artifacts.loadContentError")}
                error={contentQuery.error}
              />
            ) : null}

            {contentQuery.error instanceof ArtifactViewMismatchError ||
            (manifestResponse &&
              contentResponse &&
              !contentQuery.isError &&
              !liveExportReadPending &&
              !contentReferenceMatches) ? (
              <p role="alert" data-testid="artifact-profile-mismatch-content">
                {t("pages.artifacts.profileMismatch")}
              </p>
            ) : null}

            {!isMetadataOnlyArtifact &&
            !contentQuery.isLoading &&
            !contentQuery.isError &&
            content ? (
              <>
                <div className="grid gap-2 md:grid-cols-5">
                  <div className="border-line rounded-xl border p-2 text-sm">
                    <p className="text-muted text-xs uppercase">
                      {t("pages.artifacts.contentFields.mode")}
                    </p>
                    <p className="font-semibold">{content.mode}</p>
                  </div>
                  <div className="border-line rounded-xl border p-2 text-sm">
                    <p className="text-muted text-xs uppercase">
                      {t("pages.artifacts.contentFields.mediaType")}
                    </p>
                    <p className="font-semibold">{content.media_type}</p>
                  </div>
                  <div className="border-line rounded-xl border p-2 text-sm">
                    <p className="text-muted text-xs uppercase">
                      {t("pages.artifacts.contentFields.artifactSize")}
                    </p>
                    <p className="font-semibold">
                      {formatBytes(content.size_bytes)}
                    </p>
                  </div>
                  <div className="border-line rounded-xl border p-2 text-sm">
                    <p className="text-muted text-xs uppercase">
                      {t("pages.artifacts.contentFields.previewLimit")}
                    </p>
                    <p className="font-semibold">
                      {formatBytes(content.max_bytes)}
                    </p>
                  </div>
                  <div className="border-line rounded-xl border p-2 text-sm">
                    <p className="text-muted text-xs uppercase">
                      {t("pages.artifacts.contentFields.truncated")}
                    </p>
                    <p className="font-semibold">
                      {content.truncated ? t("common.yes") : t("common.no")}
                    </p>
                  </div>
                </div>

                <div
                  className="border-line rounded-xl border p-2 text-sm"
                  data-testid="artifact-canon-read-status"
                >
                  <p className="text-muted text-xs uppercase">
                    {t("pages.artifacts.contentFields.canonReadStatus")}
                  </p>
                  <p className="font-semibold">{content.canon_read_status}</p>
                </div>

                {content.truncated ? (
                  <div className="border-warning/30 bg-warning/5 text-warning flex flex-wrap items-center gap-2 rounded-xl border p-3 text-sm">
                    <span>{t("pages.artifacts.previewTruncated")}</span>
                    {canLoadMore ? (
                      <button
                        type="button"
                        onClick={() => {
                          const nextLimit = nextPreviewLimit(previewLimit);
                          if (nextLimit !== null) {
                            setPreviewLimit(nextLimit);
                          }
                        }}
                        className="border-warning/30 bg-panel text-text rounded-lg border px-2 py-1 text-xs font-semibold"
                      >
                        {t("common.loadLargerPreview")}
                      </button>
                    ) : (
                      <span>{t("common.maxPreviewReached")}</span>
                    )}
                  </div>
                ) : null}

                {viewerDescriptor?.relatedRefs.length ? (
                  <div className="bg-surface/70 border-line rounded-xl border p-3">
                    <p className="text-muted mb-2 text-xs font-semibold uppercase">
                      {t("pages.artifacts.relatedRefs")}
                    </p>
                    <div className="flex flex-wrap gap-2">
                      {viewerDescriptor.relatedRefs.map((ref) => (
                        <Link
                          key={`${ref.label}:${ref.identityKey}`}
                          to={buildArtifactHref(ref.artifactId, {
                            artifactRef: ref.artifactRef,
                          })}
                          className="border-line bg-panel rounded-full border px-2 py-1 text-xs font-semibold"
                        >
                          {ref.label}
                        </Link>
                      ))}
                    </div>
                  </div>
                ) : null}

                {content.predictive_coverage_diagnostic ? (
                  <section
                    className="border-line rounded-xl border p-3"
                    data-testid="artifact-predictive-coverage-diagnostic"
                  >
                    <h3 className="mb-1 text-sm font-semibold">
                      {t("pages.artifacts.predictiveCoverage.title")}
                    </h3>
                    <p className="text-muted mb-3 text-sm">
                      {t("pages.artifacts.predictiveCoverage.limitedNotice")}
                    </p>
                    <dl className="grid grid-cols-1 gap-3 text-sm md:grid-cols-2 lg:grid-cols-3">
                      <div>
                        <dt className="text-muted">
                          {t("pages.artifacts.predictiveCoverage.assessment")}
                        </dt>
                        <dd>
                          {content.predictive_coverage_diagnostic.assessment}
                        </dd>
                      </div>
                      <div>
                        <dt className="text-muted">
                          {t(
                            "pages.artifacts.predictiveCoverage.sourceMaterialization",
                          )}
                        </dt>
                        <dd>
                          {
                            content.predictive_coverage_diagnostic
                              .source_materialization
                          }
                        </dd>
                      </div>
                      <div>
                        <dt className="text-muted">
                          {t("pages.artifacts.contentFields.canonReadStatus")}
                        </dt>
                        <dd>
                          {
                            content.predictive_coverage_diagnostic
                              .canon_read_status
                          }
                        </dd>
                      </div>
                      <div>
                        <dt className="text-muted">
                          {t(
                            "pages.artifacts.predictiveCoverage.producerAttestationStatus",
                          )}
                        </dt>
                        <dd>
                          {
                            content.predictive_coverage_diagnostic
                              .producer_attestation_status
                          }
                        </dd>
                      </div>
                      <div className="md:col-span-2 lg:col-span-3">
                        <dt className="text-muted">
                          {t("pages.artifacts.predictiveCoverage.mayNotUseFor")}
                        </dt>
                        <dd>
                          {content.predictive_coverage_diagnostic.may_not_use_for.join(
                            ", ",
                          )}
                        </dd>
                      </div>
                    </dl>
                  </section>
                ) : null}

                {content.kind === "ir.discrete_distribution_summary" &&
                freshHistogram ? (
                  <DistributionalHistogramPreview
                    distributionalHistogram={freshHistogram}
                  />
                ) : null}

                {content.kind === "scientist.llm_model_adjudication" &&
                content.media_type === "application/json" &&
                content.mode === "json" &&
                manifestProfileSha256 &&
                content.manifest_profile_sha256 === manifestProfileSha256 &&
                !content.truncated &&
                !contentQuery.isFetching &&
                !contentQuery.isPlaceholderData &&
                !manifestQuery.isFetching &&
                !manifestQuery.isError &&
                typeof resolvedPreview === "object" &&
                resolvedPreview !== null &&
                "profile_comparison" in resolvedPreview ? (
                  <ProfileComparisonView preview={resolvedPreview} />
                ) : null}
                {renderArtifactViewer({
                  kind: content.kind,
                  ...(manifest && contentHasDecisionQuantity
                    ? { quantityTimePlacement: "manifest" as const }
                    : {}),
                  preview: resolvedPreview,
                  view: activeView,
                  onViewChange: selectView,
                })}

                {!selectedCandidateView &&
                (content.kind === "scientist.decision_packet" ||
                  content.kind === "decision_packet") ? (
                  <BureaucraticArtifactView
                    artifactRef={expectedRef ?? { artifact_id: artifactId }}
                  />
                ) : null}
              </>
            ) : null}
            {!content && freshHistogram ? (
              <div data-testid="artifact-candidate-histogram">
                <DistributionalHistogramPreview
                  distributionalHistogram={freshHistogram}
                />
              </div>
            ) : null}
          </div>
        ) : null}

        {activeTab === "schema" ? (
          <div className="space-y-3">
            {schemaQuery.isLoading ? (
              <p className="text-muted text-sm">
                {t("pages.artifacts.loadingSchema")}
              </p>
            ) : null}
            {schemaQuery.isError ? (
              <ApiErrorAlert
                title={t("pages.artifacts.loadSchemaError")}
                error={schemaQuery.error}
              />
            ) : null}

            {manifestResponse &&
            schemaResponse &&
            !schemaQuery.isError &&
            !schemaReferenceMatches ? (
              <p role="alert" data-testid="artifact-profile-mismatch-schema">
                {t("pages.artifacts.profileMismatch")}
              </p>
            ) : null}

            {!schemaQuery.isLoading && !schemaQuery.isError && schemaView ? (
              <>
                <dl className="grid grid-cols-1 gap-3 text-sm md:grid-cols-2">
                  <div>
                    <dt className="text-muted">
                      {t("pages.artifacts.schemaFields.name")}
                    </dt>
                    <dd>{schemaView.schema_name ?? "-"}</dd>
                  </div>
                  <div>
                    <dt className="text-muted">
                      {t("pages.artifacts.schemaFields.version")}
                    </dt>
                    <dd>{schemaView.schema_version ?? "-"}</dd>
                  </div>
                  <div data-testid="artifact-schema-canon-read-status">
                    <dt className="text-muted">
                      {t("pages.artifacts.schemaFields.canonReadStatus")}
                    </dt>
                    <dd>{schemaView.canon_read_status}</dd>
                  </div>
                </dl>

                {(schemaView.top_level_keys ?? []).length ? (
                  <div className="border-line rounded-xl border p-3">
                    <p className="text-muted mb-2 text-xs font-semibold uppercase">
                      {t("pages.artifacts.topLevelKeys")}
                    </p>
                    <div className="flex flex-wrap gap-2">
                      {(schemaView.top_level_keys ?? []).map((key) => (
                        <span
                          key={key}
                          className="border-line bg-panel rounded-lg border px-2 py-1 font-mono text-xs"
                        >
                          {key}
                        </span>
                      ))}
                    </div>
                  </div>
                ) : (
                  <EmptyState
                    title={t("pages.artifacts.noSchemaKeysTitle")}
                    body={t("pages.artifacts.noSchemaKeysBody")}
                  />
                )}
              </>
            ) : null}
          </div>
        ) : null}

        {activeTab === "lineage" ? (
          <div className="space-y-3">
            {lineageQuery.isLoading ? (
              <p className="text-muted text-sm">
                {t("pages.artifacts.loadingLineage")}
              </p>
            ) : null}
            {lineageQuery.isError ? (
              <ApiErrorAlert
                title={t("pages.artifacts.loadLineageError")}
                error={lineageQuery.error}
              />
            ) : null}

            {manifestResponse &&
            lineageResponse &&
            !lineageQuery.isError &&
            !lineageReferenceMatches ? (
              <p role="alert" data-testid="artifact-profile-mismatch-lineage">
                {t("pages.artifacts.profileMismatch")}
              </p>
            ) : null}

            {!lineageQuery.isLoading && !lineageQuery.isError && lineageView ? (
              <>
                <div className="grid gap-2 md:grid-cols-4">
                  <div className="border-line rounded-xl border p-2 text-sm">
                    <p className="text-muted text-xs uppercase">
                      {t("pages.artifacts.lineageFields.nodes")}
                    </p>
                    <p className="font-semibold">{lineageView.total_nodes}</p>
                  </div>
                  <div className="border-line rounded-xl border p-2 text-sm">
                    <p className="text-muted text-xs uppercase">
                      {t("pages.artifacts.lineageFields.edges")}
                    </p>
                    <p className="font-semibold">{lineageView.total_edges}</p>
                  </div>
                  <div className="border-line rounded-xl border p-2 text-sm">
                    <p className="text-muted text-xs uppercase">
                      {t("pages.artifacts.lineageFields.complete")}
                    </p>
                    <p className="font-semibold">
                      {lineageView.is_complete
                        ? t("common.yes")
                        : t("common.no")}
                    </p>
                  </div>
                  <div className="border-line rounded-xl border p-2 text-sm">
                    <p className="text-muted text-xs uppercase">
                      {t("pages.artifacts.lineageFields.size")}
                    </p>
                    <p className="font-semibold">
                      {formatBytes(lineageView.total_size_bytes)}
                    </p>
                  </div>
                </div>

                <LineageGraph
                  nodes={lineageGraphNodes ?? []}
                  edges={lineageGraphEdges ?? []}
                  artifactHrefFor={(ref) =>
                    buildArtifactHref(ref.artifact_id, { artifactRef: ref })
                  }
                  rootArtifactIds={lineageGraphRootIds ?? []}
                  rootArtifactRefs={lineageGraphRootRefs ?? []}
                />

                {lineageView.missing_artifact_ids.length > 0 ? (
                  <p className="text-warning text-sm">
                    {t("pages.artifacts.missingArtifacts", {
                      artifacts: lineageView.missing_artifact_ids.join(", "),
                    })}
                  </p>
                ) : null}

                {lineageView.corrupted_artifact_ids.length > 0 ? (
                  <p className="text-danger text-sm">
                    {t("pages.artifacts.corruptedArtifacts", {
                      artifacts: lineageView.corrupted_artifact_ids.join(", "),
                    })}
                  </p>
                ) : null}
              </>
            ) : null}
          </div>
        ) : null}
      </Card>
    </div>
  );
}
