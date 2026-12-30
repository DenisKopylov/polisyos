import { useQuery } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import type { ReactNode } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
import { onTestFinished } from "vitest";

import { RuntimeApiRequestError } from "@/api/http";
import { queryKeys } from "@/api/queryKeys";
import type { components } from "@/api/types";
import { artifactContentSchema } from "@/api/validators";
import {
  evidenceArtifactRefKey,
  parseEvidenceArtifactRefKey,
  type EvidenceArtifactRef,
} from "@/shared/lib/domain/evidence";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import ukCatalog from "@/shared/i18n/locales/uk.json" with { type: "json" };
import { formatDate } from "@/shared/lib/utils";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { renderRouteWithProviders } from "@/test/routes";

const DEFAULT_PROFILE = `sha256:${"c".repeat(64)}`;
const DEFAULT_ARTIFACT_REF = {
  artifact_id: "artifact-1",
  kind: "decision_packet",
  media_type: "application/json",
  manifest_profile_sha256: null,
};
const HISTOGRAM_ARTIFACT_REF = {
  artifact_id: "artifact-histogram",
  kind: "ir.discrete_distribution_summary",
  media_type: "application/json",
  manifest_profile_sha256: DEFAULT_PROFILE,
};
const R3_BASELINE_REF = {
  artifact_id:
    "sha256:9e83b44da3b3f57287252e8bcf46e478e0f8632d83961a0e554058643101ddba",
  kind: "ir.discrete_distribution_summary",
  media_type: "application/json",
  manifest_profile_sha256:
    "sha256:0ca9717fbefd35df8991fdbf5ddc3797ef35a90f63dcc2c3d0802b0f0ad3b3fa",
};
const R3_BASELINE_SOURCE_REF = {
  artifact_id:
    "sha256:ec8d55627d314061852d866cf19c3ce3c4de290c926265831cd3020457238956",
  kind: "foundry.state_snapshot",
  media_type: "application/json",
  manifest_profile_sha256:
    "sha256:b6c7195083d2f3fc492940e929455119d6c628c32f1178c55b57f7df7f1c536b",
};
const R3_BASELINE_HISTOGRAM = {
  authority_scope: "descriptive_only",
  measurement_status: "measured",
  reason_code: "none",
  role: "baseline",
  slot_id: "agents.income",
  unit_id: "usd",
  unit: {
    kind: "money",
    currency: "USD",
    nominal_year: null,
    price_base: null,
  },
  source_snapshot_ref: R3_BASELINE_SOURCE_REF,
  sample_size: 10,
  weighting_mode: "uniform",
  bins: [
    { lower_edge: 80, upper_edge: 244, probability: 0.3 },
    { lower_edge: 244, upper_edge: 408, probability: 0.2 },
    { lower_edge: 408, upper_edge: 572, probability: 0.2 },
    { lower_edge: 572, upper_edge: 736, probability: 0.2 },
    { lower_edge: 736, upper_edge: 900, probability: 0.1 },
  ],
};
const UNQUALIFIED_ARTIFACT_REF = { artifact_id: "artifact-1" };
const DEFAULT_MANIFEST_QUERY_RESULT = {
  data: {
    artifact: {
      artifact_id: "artifact-1",
      byte_size: 1024,
      created_at: "2026-03-10T09:00:00Z",
      kind: "decision_packet",
      manifest_profile_sha256: DEFAULT_PROFILE,
      media_type: "application/json",
      producer_component: "atlas",
      schema_name: "decision",
      schema_version: "1.0.0",
    },
  },
  error: null,
  isError: false,
  isLoading: false,
};

const {
  getArtifactViewerDescriptorMock,
  renderArtifactViewerMock,
  useArtifactContentMock,
  useArtifactLineageMock,
  useArtifactManifestMock,
  useArtifactSchemaMock,
} = vi.hoisted(() => ({
  getArtifactViewerDescriptorMock: vi.fn(),
  renderArtifactViewerMock: vi.fn(),
  useArtifactContentMock: vi.fn(),
  useArtifactLineageMock: vi.fn(),
  useArtifactManifestMock: vi.fn(),
  useArtifactSchemaMock: vi.fn(),
}));

vi.mock("@/api/hooks/useArtifactContent", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/hooks/useArtifactContent")>()),
  useArtifactContent: (...args: unknown[]) => useArtifactContentMock(...args),
}));

vi.mock("@/api/hooks/useArtifactLineage", () => ({
  useArtifactLineage: (...args: unknown[]) => useArtifactLineageMock(...args),
}));

vi.mock("@/api/hooks/useArtifactManifest", () => ({
  useArtifactManifest: (...args: unknown[]) => useArtifactManifestMock(...args),
}));

vi.mock("@/api/hooks/useArtifactSchema", () => ({
  useArtifactSchema: (...args: unknown[]) => useArtifactSchemaMock(...args),
}));

vi.mock("@/features/artifacts/components/ArtifactViewerRegistry", () => ({
  getArtifactViewerDescriptor: (...args: unknown[]) =>
    getArtifactViewerDescriptorMock(...args),
  renderArtifactViewer: (...args: unknown[]) =>
    renderArtifactViewerMock(...args),
}));

vi.mock("@/features/artifacts/bureaucratic/BureaucraticArtifactView", () => ({
  BureaucraticArtifactView: ({
    artifactRef,
  }: {
    artifactRef: {
      artifact_id: string;
      manifest_profile_sha256?: string | null;
    };
  }) => (
    <div data-testid="bureaucratic-artifact-view">
      {JSON.stringify(artifactRef)}
    </div>
  ),
}));

vi.mock("@/shared/i18n/LocaleProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/shared/i18n/LocaleProvider")
  >("@/shared/i18n/LocaleProvider");
  const localizedInspectionKeys = new Set([
    "pages.artifacts.technicalInspection",
    "pages.artifacts.inspectionScope",
    "pages.artifacts.inspectionSubject",
    "pages.artifacts.inspectionEvidence",
    "pages.artifacts.inspectionUnavailable",
  ]);
  function useI18n() {
    const current = actual.useI18n();
    return {
      ...current,
      t: (key: string, payload?: Record<string, unknown>) =>
        localizedInspectionKeys.has(key) ||
        key.startsWith("pages.artifacts.migrationHistory.") ||
        key === "pages.artifacts.metadataOnlyTemporaryRestricted"
          ? current.t(key)
          : payload
            ? `${key}:${JSON.stringify(payload)}`
            : key,
    };
  }
  return {
    ...actual,
    useI18n,
  };
});

import { artifactRoute } from "@/features/artifacts/route";

const predictiveCoverageApiResponseFixture = {
  meta: {
    generated_at: "2026-02-11T12:00:00Z",
    request_id: "req_0123456789abcdef",
    source_kinds: [],
  },
  artifact: {
    artifact_id:
      "sha256:0842d275aa73d47d96580633444cc0a3b11697f86520fcf155c2ab7c7a33f047",
    canon_read_status: "declared_bytes_conformant",
    kind: "ir.backtest_report",
    manifest_profile_sha256:
      "sha256:7bdf7798abb83b6463e4b672f4b388730f442965f1fef930d3504b1eeef7f123",
    max_bytes: 4096,
    media_type: "application/json",
    mode: "json",
    predictive_coverage_diagnostic: {
      assessment: "limited",
      canon_read_status: "declared_bytes_conformant",
      causal_effect_status: "not_established",
      counterfactual_credibility_status: "not_established",
      effective_time_status: "not_established",
      issuer_status: "not_established",
      may_not_use_for: [
        "promotion",
        "publication",
        "policy_selection",
        "causal_effect_claim",
      ],
      measurement_status: "not_measured",
      metric: "predictive_interval_coverage",
      producer_attestation_status: "not_established",
      reason_code: "no_evaluated_intervals",
      s10_metric_mapping_status: "not_established",
      s10_threshold_status: "not_established",
      scenarios: [
        {
          interval_available_count: 0,
          interval_evaluated_count: 0,
          interval_hit_count: 0,
          interval_requested_count: 1,
          interval_type: "prediction",
          metric_name: "outcome",
          nominal_confidence_level: 0.9,
          observed_hit_rate: null,
          scenario_id: "openapi-no-intervals",
        },
      ],
      source_artifact_id:
        "sha256:0842d275aa73d47d96580633444cc0a3b11697f86520fcf155c2ab7c7a33f047",
      source_manifest_profile_sha256:
        "sha256:7bdf7798abb83b6463e4b672f4b388730f442965f1fef930d3504b1eeef7f123",
      source_materialization: "reader_materialized",
      source_schema_version: "1.0",
    },
    preview: { schema_version: "1.0" },
    size_bytes: 1024,
    truncated: false,
  },
} satisfies components["schemas"]["ArtifactContentResponse"];

const DECISION_QUANTITY_ARTIFACT_ID = "artifact-decision-quantity";
const DECISION_QUANTITY_CREATED_AT = "2026-02-11T12:00:00Z";
const CAUSAL_EFFECT_PROFILE = `sha256:${"d".repeat(64)}`;
const EVALUATOR_REPORT_PROFILE = `sha256:${"e".repeat(64)}`;

const decisionQuantityCases = [
  {
    expectedPoint: "0.0314",
    kind: "ir.causal_effect_report",
    label: "causal estimate",
    metricIds: [
      "artifact_summary_causal_effect_estimate",
      "artifact_causal_effect_estimate",
    ],
    preview: {
      confidence_interval: [0.02, 0.04],
      confidence_level: 0.95,
      estimand: "ATT",
      inference_method: "bootstrap",
      method: "synthetic_control",
      n_control: 50,
      n_treated: 50,
      point_estimate: 0.0314,
      post_periods: 5,
      pre_periods: 5,
      sample_size: 100,
      schema_version: "1.1",
      standard_error: 0.004,
      status: "success",
    },
    profile: CAUSAL_EFFECT_PROFILE,
  },
  {
    expectedPoint: "0.4",
    kind: "scientist.evaluator_report",
    label: "evaluator score",
    metricIds: [
      "artifact_summary_evaluator_total_score",
      "artifact_evaluator_total_score",
    ],
    preview: {
      diagnostics: [],
      reasons: [],
      replanning_hints: [],
      schema_version: "1.0",
      scores: {
        budget_score: 0.1,
        constraints_score: 0.5,
        data_quality_score: 0.6,
        kpi_score: 0.6,
        total_score: 0.4,
        uncertainty_score: 0.5,
      },
      verdict: "APPROVE",
    },
    profile: EVALUATOR_REPORT_PROFILE,
  },
] as const;

function makeDecisionQuantityContent(
  kind: string,
  profile: string,
  preview: unknown,
) {
  return artifactContentSchema.parse({
    meta: {
      generated_at: DECISION_QUANTITY_CREATED_AT,
      request_id: "req_decision_quantity_route",
      source_kinds: [],
    },
    artifact: {
      artifact_id: DECISION_QUANTITY_ARTIFACT_ID,
      canon_read_status: "declared_bytes_conformant",
      kind,
      manifest_profile_sha256: profile,
      max_bytes: 4096,
      media_type: "application/json",
      mode: "json",
      preview,
      size_bytes: 1024,
      truncated: false,
    },
  });
}

function makeDistributionalHistogramContent(distributionalHistogram?: unknown) {
  return artifactContentSchema.parse({
    meta: {
      generated_at: "2026-12-01T09:00:00Z",
      request_id: "req_distributional_histogram_route",
      source_kinds: [],
    },
    artifact: {
      artifact_id: "artifact-histogram",
      canon_read_status: "declared_bytes_conformant",
      kind: "ir.discrete_distribution_summary",
      manifest_profile_sha256: DEFAULT_PROFILE,
      max_bytes: 4096,
      media_type: "application/json",
      mode: "json",
      preview: {
        metadata: {
          bins: [{ lower_edge: -1000, upper_edge: 1000, probability: 1 }],
          metric_importance_weights: [1000],
        },
        quantiles: { p50: null, p90: 900 },
        paired_difference_distribution: { status: "unavailable" },
      },
      size_bytes: 1024,
      truncated: false,
      ...(distributionalHistogram === undefined
        ? {}
        : { distributional_histogram: distributionalHistogram }),
    },
  });
}

const validDistributionalHistogram = {
  authority_scope: "descriptive_only",
  measurement_status: "measured",
  reason_code: "none",
  role: "counterfactual",
  slot_id: "agents.income",
  unit_id: "unit:usd",
  unit: {
    kind: "money",
    currency: "USD",
    nominal_year: 2024,
    price_base: "nominal",
  },
  source_snapshot_ref: {
    artifact_id: `sha256:${"a".repeat(64)}`,
    kind: "foundry.state_snapshot",
    media_type: "application/json",
    manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
  },
  sample_size: 10,
  weighting_mode: "importance_weighted",
  bins: [
    { lower_edge: 80, upper_edge: 244, probability: 0.2 },
    { lower_edge: 244, upper_edge: 408, probability: 0.2 },
    { lower_edge: 408, upper_edge: 572, probability: 0.2 },
    { lower_edge: 572, upper_edge: 736, probability: 0.2 },
    { lower_edge: 736, upper_edge: 900, probability: 0.2 },
  ],
};

function setDistributionalHistogramContent(distributionalHistogram?: unknown) {
  const content = makeDistributionalHistogramContent(distributionalHistogram);
  const manifest = {
    artifact_id: content.artifact.artifact_id,
    byte_size: content.artifact.size_bytes,
    created_at: "2026-12-01T09:00:00Z",
    kind: content.artifact.kind,
    manifest_profile_sha256: content.artifact.manifest_profile_sha256,
    media_type: content.artifact.media_type,
    producer_component: "artifact-inspector",
    schema_name: "ir.discrete_distribution_summary",
    schema_version: "1.0",
  };
  useArtifactManifestMock.mockReturnValue({
    data: { artifact: manifest },
    dataUpdatedAt: 1,
    error: null,
    isError: false,
    isFetching: false,
    isLoading: false,
    refetch: vi.fn().mockResolvedValue({
      data: { artifact: manifest },
      dataUpdatedAt: 1,
      isError: false,
    }),
  });
  useArtifactContentMock.mockReturnValue({
    data: content,
    dataUpdatedAt: 1,
    error: null,
    isError: false,
    isFetching: false,
    isLoading: false,
    refetch: vi.fn().mockResolvedValue({
      data: content,
      dataUpdatedAt: 1,
      isError: false,
    }),
  });
  return content;
}

function selectedHistogramRoute() {
  return `/artifacts/${HISTOGRAM_ARTIFACT_REF.artifact_id}?tab=content&artifactRefKey=${encodeURIComponent(evidenceArtifactRefKey(HISTOGRAM_ARTIFACT_REF))}`;
}

function selectedR3HistogramRoute() {
  return `/artifacts/${R3_BASELINE_REF.artifact_id}?tab=content&artifactRefKey=${encodeURIComponent(evidenceArtifactRefKey(R3_BASELINE_REF))}`;
}

function makeR3HistogramContent(distributionalHistogram: unknown) {
  return {
    meta: {
      request_id: "f732a4d96ae04fa6be16ad8d481b6db2",
      generated_at: "2026-12-01T12:42:54.475921Z",
      source_kinds: [],
    },
    artifact: {
      artifact_id: R3_BASELINE_REF.artifact_id,
      canon_read_status: "declared_bytes_conformant",
      kind: R3_BASELINE_REF.kind,
      manifest_profile_sha256: R3_BASELINE_REF.manifest_profile_sha256,
      max_bytes: 65536,
      media_type: R3_BASELINE_REF.media_type,
      mode: "json",
      preview: null,
      decision_packet_preview: null,
      predictive_coverage_diagnostic: null,
      size_bytes: 2034,
      truncated: false,
      distributional_histogram: distributionalHistogram,
    },
  };
}

const R3_MANIFEST_REFUSAL = {
  type: "https://polisyos.dev/problems/conflict",
  title: "Authority surface admission blocked",
  status: 409,
  detail:
    "Artifact surface blocked or downgraded by composed authority surface admission",
  code: "authority_surface_admission_blocked",
  instance:
    "/api/v1/artifacts/sha256:9e83b44da3b3f57287252e8bcf46e478e0f8632d83961a0e554058643101ddba",
  request_id: "5a852161426242519bcbb81fd20acc41",
  error: "conflict",
  status_code: 409,
  context: {
    request_id: "5a852161426242519bcbb81fd20acc41",
    tenant: "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
    artifact_id: R3_BASELINE_REF.artifact_id,
  },
  extensions: {
    artifact_ref_or_route: `cas-manifest://${R3_BASELINE_REF.artifact_id}`,
  },
};

function makeR3HistogramRefusal() {
  return {
    authority_scope: "descriptive_only",
    measurement_status: "not_measured",
    reason_code: "distribution_attempt_not_selected",
    role: null,
    slot_id: null,
    unit_id: null,
    unit: null,
    source_snapshot_ref: null,
    sample_size: null,
    weighting_mode: null,
    bins: [],
  };
}

async function installActualArtifactQueries() {
  const clientModule =
    await vi.importActual<typeof import("@/api/client")>("@/api/client");
  const originalGet = clientModule.runtimeApiClient.GET.bind(
    clientModule.runtimeApiClient,
  ) as (path: string, options?: Record<string, unknown>) => Promise<unknown>;
  const getSpy = vi.spyOn(clientModule.runtimeApiClient, "GET");
  getSpy.mockImplementation(((
    path: string,
    options?: Record<string, unknown>,
  ) =>
    originalGet(path, {
      ...options,
      baseUrl: "http://localhost",
    })) as typeof clientModule.runtimeApiClient.GET);
  onTestFinished(() => getSpy.mockRestore());

  const contentModule = await vi.importActual<
    typeof import("@/api/hooks/useArtifactContent")
  >("@/api/hooks/useArtifactContent");
  const manifestModule = await vi.importActual<
    typeof import("@/api/hooks/useArtifactManifest")
  >("@/api/hooks/useArtifactManifest");
  useArtifactContentMock.mockImplementation((...args: unknown[]) =>
    contentModule.useArtifactContent(
      args[0] as EvidenceArtifactRef | string | undefined,
      args[1] as Parameters<typeof contentModule.useArtifactContent>[1],
    ),
  );
  useArtifactManifestMock.mockImplementation((...args: unknown[]) =>
    manifestModule.useArtifactManifest(
      args[0] as EvidenceArtifactRef | string | undefined,
      args[1] as Parameters<typeof manifestModule.useArtifactManifest>[1],
    ),
  );
}

function setDecisionQuantityRouteData(
  kind: string,
  preview: unknown,
  selectedProfile: string,
  contentProfile = selectedProfile,
) {
  useArtifactManifestMock.mockReturnValue({
    data: {
      artifact: {
        artifact_id: DECISION_QUANTITY_ARTIFACT_ID,
        byte_size: 1024,
        created_at: DECISION_QUANTITY_CREATED_AT,
        kind,
        manifest_profile_sha256: selectedProfile,
        media_type: "application/json",
        producer_component: "artifact-inspector",
        schema_name: kind,
        schema_version: kind === "ir.causal_effect_report" ? "1.1" : "1.0",
      },
    },
    error: null,
    isError: false,
    isLoading: false,
  });
  useArtifactContentMock.mockReturnValue({
    data: makeDecisionQuantityContent(kind, contentProfile, preview),
    error: null,
    isError: false,
    isLoading: false,
  });
}

function mutableRecord(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new TypeError("expected mutable fixture record");
  }
  return value as Record<string, unknown>;
}

function mountArtifactPage(
  initialEntry = "/artifacts/artifact-1?tab=content",
  extra?: ReactNode,
) {
  return renderRouteWithProviders({
    element: (
      <>
        {extra}
        {artifactRoute.element}
      </>
    ),
    path: `/${artifactRoute.path}`,
    initialEntry,
  });
}

async function renderArtifactPage(initialEntry?: string, extra?: ReactNode) {
  mountArtifactPage(initialEntry, extra);
  await screen.findByTestId("artifact-page", {}, { timeout: 7000 });
}

function SwitchToUkrainian() {
  const { setLocale } = useI18n();
  return (
    <button type="button" onClick={() => setLocale("uk")}>
      Switch to Ukrainian
    </button>
  );
}

type TechnicalInspectionRef = EvidenceArtifactRef & {
  artifact_id: string;
  kind: string;
  media_type: string;
  manifest_profile_sha256: string;
};

const TECHNICAL_INSPECTION_SUBJECT = {
  artifact_id: `sha256:${"a".repeat(64)}`,
  kind: "foundry.method_artifact_output",
  media_type: "application/json",
  manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
} satisfies TechnicalInspectionRef;
const TECHNICAL_INSPECTION_EVIDENCE_ID = `sha256:${"c".repeat(64)}`;
const TECHNICAL_INSPECTION_EVIDENCE_PROFILE = `sha256:${"d".repeat(64)}`;
const TECHNICAL_INSPECTION_MAX_BYTES = 64 * 1024;
const TECHNICAL_INSPECTION_PREVIEW = {
  schema_version: "1.0",
  occurrence_id: "occurrence-technical-inspection",
  invocation_id: "invocation-technical-inspection",
  node_id: "method-node-technical-inspection",
  artifact_key: "method-output-technical-inspection",
  payload: {
    result: "read-only preview",
    witness: "technical-inspection-raw-json-visible",
  },
};

type TechnicalInspectionResponse = ReturnType<typeof HttpResponse.json>;

function technicalInspectionHref(
  subject: TechnicalInspectionRef = TECHNICAL_INSPECTION_SUBJECT,
  evidenceId = TECHNICAL_INSPECTION_EVIDENCE_ID,
  evidenceProfile = TECHNICAL_INSPECTION_EVIDENCE_PROFILE,
) {
  const params = new URLSearchParams({
    tab: "content",
    artifactRefKey: evidenceArtifactRefKey(subject),
    technical_inspection_evidence_id: evidenceId,
    technical_inspection_evidence_profile_sha256: evidenceProfile,
  });
  return `/artifacts/${subject.artifact_id}?${params.toString()}`;
}

function technicalInspectionContent(
  subject: TechnicalInspectionRef = TECHNICAL_INSPECTION_SUBJECT,
  preview: unknown = TECHNICAL_INSPECTION_PREVIEW,
) {
  return {
    meta: {
      generated_at: "2026-12-16T12:00:00Z",
      request_id: "req-technical-inspection",
      source_kinds: [],
    },
    artifact: {
      ...subject,
      canon_read_status: "not_evaluated",
      max_bytes: TECHNICAL_INSPECTION_MAX_BYTES,
      mode: "json",
      preview,
      size_bytes: 384,
      truncated: false,
    },
  } satisfies components["schemas"]["ArtifactContentResponse"];
}

function installTechnicalInspectionHandlers(
  respond: (
    request: Request,
    readNumber: number,
  ) => TechnicalInspectionResponse | Promise<TechnicalInspectionResponse>,
) {
  const requests: Array<{ method: string; url: URL }> = [];
  server.use(
    http.get("*/api/v1/auth/me", () =>
      HttpResponse.json(TEST_AUTH_ME_RESPONSE),
    ),
    http.get("*/api/v1/artifacts/:artifactId/content", ({ request }) => {
      requests.push({ method: request.method, url: new URL(request.url) });
      return respond(request, requests.length);
    }),
  );
  return requests;
}

function TechnicalInspectionRouteProbe({
  nextEvidenceId,
  nextEvidenceProfile,
}: {
  nextEvidenceId?: string;
  nextEvidenceProfile?: string;
}) {
  const location = useLocation();
  const [, setSearchParams] = useSearchParams();
  return (
    <>
      <output data-testid="technical-inspection-url">
        {location.pathname}
        {location.search}
      </output>
      {nextEvidenceId && nextEvidenceProfile ? (
        <button
          type="button"
          onClick={() =>
            setSearchParams((current) => {
              const next = new URLSearchParams(current);
              next.set("technical_inspection_evidence_id", nextEvidenceId);
              next.set(
                "technical_inspection_evidence_profile_sha256",
                nextEvidenceProfile,
              );
              return next;
            })
          }
        >
          Select another inspection proof
        </button>
      ) : null}
    </>
  );
}

describe("ArtifactInspectorPage", () => {
  function migrationHistoryFixture(
    outcome: "converted" | "blocked" | "error" = "converted",
  ) {
    const converted = outcome === "converted";
    return {
      family: "dataset_manifest",
      rule_version: "2.1",
      source_version: "1.0",
      target_version: "2.0",
      outcome,
      reason: converted ? null : `recorded-${outcome}-reason`,
      source_ref: {
        artifact_id: "migration-source",
        kind: "dataset_manifest",
        media_type: "application/json",
        manifest_profile_sha256: `sha256:${"a".repeat(64)}`,
      },
      target_ref: converted
        ? {
            artifact_id: "migration-target",
            kind: "dataset_manifest",
            media_type: "application/json",
            manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
          }
        : null,
      event_time: "2026-12-15T09:00:00Z",
      record_time: "2026-12-15T09:00:01Z",
      purpose: "migration_verification",
      current_authority: "not_established",
    };
  }

  function setMigrationReceipt(
    history?: unknown,
    kind = "runtime.migration_receipt",
  ) {
    const manifest = {
      ...DEFAULT_MANIFEST_QUERY_RESULT.data.artifact,
      kind,
      ...(history === undefined ? {} : { migration_history: history }),
    };
    useArtifactManifestMock.mockReturnValue({
      ...DEFAULT_MANIFEST_QUERY_RESULT,
      data: { artifact: manifest },
    });
    useArtifactContentMock.mockReturnValue({
      data: {
        artifact: {
          artifact_id: manifest.artifact_id,
          manifest_profile_sha256: manifest.manifest_profile_sha256,
          kind,
          max_bytes: 65536,
          media_type: "application/json",
          mode: "json",
          canon_read_status: "not_evaluated",
          size_bytes: 256,
          truncated: false,
          preview: { raw: "migration-receipt-raw-payload-must-not-render" },
        },
      },
      error: null,
      isError: false,
      isFetching: false,
      isLoading: false,
    });
    const sourceRef = (
      history as
        | {
            source_ref?: {
              artifact_id: string;
              kind: string;
              media_type: string;
              manifest_profile_sha256: string;
            };
          }
        | undefined
    )?.source_ref;
    const currentRef = {
      artifact_id: manifest.artifact_id,
      kind,
      media_type: manifest.media_type,
      manifest_profile_sha256: manifest.manifest_profile_sha256,
    };
    const lineageNodes = [
      {
        artifact_id: manifest.artifact_id,
        manifest_profile_sha256: manifest.manifest_profile_sha256,
        depth: 0,
        kind,
        media_type: manifest.media_type,
        status: "ok",
      },
      ...(sourceRef
        ? [
            {
              artifact_id: sourceRef.artifact_id,
              manifest_profile_sha256: sourceRef.manifest_profile_sha256,
              depth: 1,
              kind: sourceRef.kind,
              media_type: sourceRef.media_type,
              status: "ok",
            },
          ]
        : []),
    ];
    const lineageEdges = sourceRef
      ? [
          {
            parent_artifact_id: sourceRef.artifact_id,
            parent_manifest_profile_sha256: sourceRef.manifest_profile_sha256,
            child_artifact_id: manifest.artifact_id,
            child_manifest_profile_sha256: manifest.manifest_profile_sha256,
            role: "migration_source",
          },
        ]
      : [];
    useArtifactLineageMock.mockReturnValue({
      data: {
        lineage: {
          corrupted_artifact_ids: [],
          edges: lineageEdges,
          is_complete: true,
          missing_artifact_ids: [],
          nodes: lineageNodes,
          root_artifact_ids: [manifest.artifact_id],
          root_artifact_refs: [currentRef],
          total_edges: lineageEdges.length,
          total_nodes: lineageNodes.length,
          total_size_bytes: manifest.byte_size,
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });
  }

  beforeEach(() => {
    getArtifactViewerDescriptorMock.mockReset();
    getArtifactViewerDescriptorMock.mockReturnValue({
      relatedRefs: [
        {
          artifactId: "related-1",
          artifactRef: {
            artifact_id: "related-1",
            kind: "input",
            media_type: "application/json",
            manifest_profile_sha256: null,
          },
          label: "input",
        },
      ],
    });
    renderArtifactViewerMock.mockReset();
    renderArtifactViewerMock.mockReturnValue(
      <div data-testid="artifact-viewer">Rendered viewer</div>,
    );
    useArtifactManifestMock.mockReset();
    useArtifactManifestMock.mockReturnValue(DEFAULT_MANIFEST_QUERY_RESULT);
    useArtifactContentMock.mockReset();
    useArtifactContentMock.mockImplementation(
      (
        artifactRef: EvidenceArtifactRef | string | undefined,
        options?: {
          maxBytes?: number | null;
          manifestProfileSha256?: string | null;
        },
      ) => ({
        data: {
          artifact: {
            artifact_id:
              typeof artifactRef === "string"
                ? artifactRef
                : (artifactRef?.artifact_id ?? "artifact-1"),
            manifest_profile_sha256:
              (typeof artifactRef === "string"
                ? options?.manifestProfileSha256
                : artifactRef?.manifest_profile_sha256) ?? DEFAULT_PROFILE,
            kind: "decision_packet",
            max_bytes: options?.maxBytes ?? 65536,
            media_type: "application/json",
            mode: "json",
            canon_read_status: "not_evaluated",
            decision_packet_preview: {
              document_outline: [
                {
                  section_id: "policy_answer",
                  section_type: "policy",
                  title: "Recommendation",
                },
              ],
              verdict: "APPROVE",
            },
            preview: { verdict: "APPROVE" },
            size_bytes: 2048,
            truncated: (options?.maxBytes ?? 65536) < 262144,
          },
        },
        error: null,
        isError: false,
        isLoading: false,
      }),
    );
    useArtifactSchemaMock.mockReset();
    useArtifactSchemaMock.mockReturnValue({
      data: {
        schema: {
          artifact_id: "artifact-1",
          kind: "decision_packet",
          media_type: "application/json",
          canon_read_status: "not_evaluated",
          manifest_profile_sha256: DEFAULT_PROFILE,
          schema_name: "decision",
          schema_version: "1.0.0",
          top_level_keys: ["summary", "verdict"],
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useArtifactLineageMock.mockReset();
    useArtifactLineageMock.mockReturnValue({
      data: {
        lineage: {
          corrupted_artifact_ids: ["corrupted-1"],
          edges: [],
          is_complete: false,
          missing_artifact_ids: ["missing-1"],
          nodes: [
            {
              artifact_id: "artifact-1",
              depth: 0,
              kind: "decision_packet",
              status: "ok",
            },
          ],
          root_artifact_ids: ["artifact-1"],
          root_artifact_refs: [
            {
              ...DEFAULT_ARTIFACT_REF,
              manifest_profile_sha256: DEFAULT_PROFILE,
            },
          ],
          total_edges: 0,
          total_nodes: 1,
          total_size_bytes: 1024,
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });
  });

  it.each(decisionQuantityCases)(
    "shows the selected $label with its artifact creation time and typed epoch nonreceipt",
    async ({ expectedPoint, kind, metricIds, preview, profile }) => {
      const actualRegistry = await vi.importActual<
        typeof import("@/features/artifacts/components/ArtifactViewerRegistry")
      >("@/features/artifacts/components/ArtifactViewerRegistry");
      getArtifactViewerDescriptorMock.mockImplementation((input: unknown) =>
        actualRegistry.getArtifactViewerDescriptor(
          input as Parameters<
            typeof actualRegistry.getArtifactViewerDescriptor
          >[0],
        ),
      );
      renderArtifactViewerMock.mockImplementation((input: unknown) =>
        actualRegistry.renderArtifactViewer(
          input as Parameters<typeof actualRegistry.renderArtifactViewer>[0],
        ),
      );
      setDecisionQuantityRouteData(kind, preview, profile);

      await renderArtifactPage(
        `/artifacts/${DECISION_QUANTITY_ARTIFACT_ID}?tab=content&manifest_profile_sha256=${encodeURIComponent(profile)}`,
      );

      expect(screen.getAllByTestId("time-semantics")).toHaveLength(1);
      const binding = screen.getByTestId("artifact-quantity-epoch-nonreceipt");
      expect(binding).toHaveAttribute(
        "data-artifact-id",
        DECISION_QUANTITY_ARTIFACT_ID,
      );
      expect(binding).toHaveAttribute("data-manifest-profile-sha256", profile);
      expect(binding).toHaveTextContent("pages.artifacts.fields.created");
      expect(binding).toHaveTextContent(DECISION_QUANTITY_CREATED_AT);

      expect(
        within(binding).getByTestId("time-semantics-epoch"),
      ).toHaveTextContent("Epoch not established");
      expect(
        within(binding).getByTestId("time-semantics-epoch-status"),
      ).toHaveTextContent(/not established/iu);

      const decisionQuantities = screen
        .getAllByTestId("quantity")
        .filter((quantity) =>
          metricIds.some(
            (metricId) =>
              quantity.getAttribute("data-quantity-metric-id") === metricId,
          ),
        );
      expect(decisionQuantities).toHaveLength(2);
      for (const quantity of decisionQuantities) {
        expect(quantity).toHaveTextContent(expectedPoint);
        expect(quantity).toHaveAttribute("data-lineage-status", "untraced");
      }
    },
  );

  const reopenExactPolicyEdition = async (
    manifestAccess: "allowed" | "denied",
    onReaderResponse?: () => Promise<void>,
  ) => {
    const packet = {
      artifact_id: `sha256:${"a".repeat(64)}`,
      kind: "scientist.decision_packet",
      media_type: "application/json",
      manifest_profile_sha256: DEFAULT_PROFILE,
    };
    const bundle = {
      ...packet,
      artifact_id: `sha256:${"b".repeat(64)}`,
      kind: "scientist.policy_artifact_bundle",
    };
    const brief = {
      ...packet,
      artifact_id: `sha256:${"d".repeat(64)}`,
      kind: "scientist.policy_brief",
    };
    const body = {
      audience: "expert",
      selected_packet: packet,
      selected_bundle: bundle,
      selected_bundle_created_at: "2026-12-01T00:00:00Z",
      title: "Fiscal pilot",
      candidate_id: "fiscal-pilot",
      executive_summary: "The candidate covers the fiscal pilot.",
      candidate_readiness: "research_artifact",
      next_action: "review_basis",
      validity: {
        issue_status: "active",
        issue_evaluated_at: "2026-12-01T00:00:00Z",
        current_status: "stale",
        current_evaluated_at: "2026-12-02T00:00:00Z",
        current_review_required: true,
      },
      assumptions: ["Expert-only elasticity assumption."],
      uncertainty: ["The pilot covers one fiscal quarter."],
      selected_brief: brief,
    } satisfies components["schemas"]["PolicyBundleView"];
    useArtifactManifestMock.mockReturnValue({
      ...DEFAULT_MANIFEST_QUERY_RESULT,
      data: {
        artifact: {
          ...DEFAULT_MANIFEST_QUERY_RESULT.data.artifact,
          ...packet,
          inputs: [{ ...bundle, role: "artifact.policy_output_bundle_ref" }],
        },
      },
      ...(manifestAccess === "denied" && {
        isError: true,
        error: new RuntimeApiRequestError(
          {
            type: "about:blank",
            title: "Forbidden",
            detail: "Request was denied by authorization policy",
            code: "authorization_denied",
            status: 403,
            status_code: 403,
          },
          403,
          "Artifact manifest unavailable",
        ),
      }),
    });
    const requestCheck = vi.fn();
    let audience: "expert" | "reader" = "expert";
    server.use(
      http.get(
        "*/api/v1/artifacts/:artifactId/policy-view",
        async ({ request }) => {
          requestCheck(
            new URL(request.url).searchParams.get("manifest_profile_sha256"),
          );
          if (audience === "expert") return HttpResponse.json(body);
          await onReaderResponse?.();
          return HttpResponse.json({
            ...body,
            audience,
            assumptions: undefined,
            selected_brief: undefined,
          });
        },
      ),
    );
    const refKey = evidenceArtifactRefKey(packet);
    const selection =
      manifestAccess === "denied"
        ? `tab=content&artifactRefKey=${encodeURIComponent(refKey)}`
        : `manifest_profile_sha256=${encodeURIComponent(DEFAULT_PROFILE)}`;
    const { queryClient } = mountArtifactPage(
      `/artifacts/${packet.artifact_id}?${selection}`,
    );
    const first = await screen.findByTestId(
      "policy-bundle-view",
      {},
      { timeout: 7000 },
    );
    expect(first).toHaveAttribute("data-audience", "expert");
    expect(within(first).getByText("active")).toBeVisible();
    expect(within(first).getByText("stale")).toBeVisible();
    expect(
      within(first).getByText("Review the basis before use"),
    ).toBeVisible();
    expect(within(first).getByText(body.assumptions[0])).toBeVisible();
    if (manifestAccess === "denied") {
      expect(
        screen.getByTestId("artifact-reference-selection"),
      ).toHaveTextContent(refKey);
      expect(screen.queryByTestId("artifact-resolved-profile")).toBeNull();
      expect(renderArtifactViewerMock).not.toHaveBeenCalled();
    }

    audience = "reader";
    await act(() =>
      queryClient.invalidateQueries({
        queryKey: ["runtime", "artifact", packet.artifact_id, "policy-view"],
      }),
    );
    await waitFor(() => {
      expect(screen.getByTestId("policy-bundle-view")).toHaveAttribute(
        "data-audience",
        "reader",
      );
    });
    const reopened = screen.getByTestId("policy-bundle-view");
    expect(within(reopened).queryByText(body.assumptions[0])).toBeNull();
    expect(within(reopened).queryByRole("link")).toBeNull();
    expect(requestCheck.mock.calls).toEqual([
      [DEFAULT_PROFILE],
      [DEFAULT_PROFILE],
    ]);
    return reopened;
  };

  it("withholds cached expert material while a current reader response is pending", async () => {
    let releaseReader!: () => void;
    let markReaderStarted!: () => void;
    const readerHeld = new Promise<void>((resolve) => {
      releaseReader = resolve;
    });
    const readerStarted = new Promise<void>((resolve) => {
      markReaderStarted = resolve;
    });
    const transition = reopenExactPolicyEdition("allowed", async () => {
      markReaderStarted();
      await readerHeld;
    });

    await readerStarted;
    await waitFor(() => {
      expect(screen.getByRole("status")).toBeVisible();
    });
    expect(
      screen.queryByText("Expert-only elasticity assumption."),
    ).not.toBeInTheDocument();

    releaseReader();
    const reopened = await transition;
    expect(reopened).toHaveAttribute("data-audience", "reader");
    expect(
      within(reopened).queryByText("Expert-only elasticity assumption."),
    ).not.toBeInTheDocument();
  });

  it.each(["allowed", "denied"] as const)(
    "reopens the exact policy edition with current role when the generic manifest is %s",
    async (manifestAccess) => {
      const reopened = await reopenExactPolicyEdition(manifestAccess);
      expect(reopened).toBeVisible();
    },
    10000,
  );

  it("keeps policy evaluation timestamps separate from admitted epoch semantics", async () => {
    const reopened = await reopenExactPolicyEdition("allowed");
    const timeSemantics = within(reopened).getByTestId("time-semantics");
    expect(timeSemantics).toHaveAttribute(
      "data-epoch-presentation",
      "nonreceipt",
    );
    expect(timeSemantics).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    );
    expect(reopened).toHaveTextContent(
      "These reported statuses and evaluation times do not establish an admitted policy epoch or effective date.",
    );

    const formatOptions: Intl.DateTimeFormatOptions = {
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
      month: "short",
      timeZone: "UTC",
      timeZoneName: "short",
      year: "numeric",
    };
    const evaluationTimes = [
      within(reopened).getByText(
        formatDate("2026-12-01T00:00:00Z", "en", formatOptions),
        { selector: "time" },
      ),
      within(reopened).getByText(
        formatDate("2026-12-02T00:00:00Z", "en", formatOptions),
        { selector: "time" },
      ),
    ];
    expect(
      evaluationTimes.map((time) => time.getAttribute("datetime")),
    ).toEqual(["2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"]);
    expect(evaluationTimes.map((time) => time.textContent)).toEqual([
      formatDate("2026-12-01T00:00:00Z", "en", formatOptions),
      formatDate("2026-12-02T00:00:00Z", "en", formatOptions),
    ]);
  });

  it("withholds the quantity time label when the selected manifest profile differs from content", async () => {
    const selectedProfile = CAUSAL_EFFECT_PROFILE;
    const differentContentProfile = `sha256:${"f".repeat(64)}`;
    const causalCase = decisionQuantityCases[0];
    setDecisionQuantityRouteData(
      causalCase.kind,
      causalCase.preview,
      selectedProfile,
      differentContentProfile,
    );

    await renderArtifactPage(
      `/artifacts/${DECISION_QUANTITY_ARTIFACT_ID}?tab=content&manifest_profile_sha256=${encodeURIComponent(selectedProfile)}`,
    );

    expect(
      screen.getByTestId("artifact-profile-mismatch-content"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("artifact-quantity-epoch-nonreceipt"),
    ).not.toBeInTheDocument();
    expect(renderArtifactViewerMock).not.toHaveBeenCalled();
  });

  it.each([
    {
      error: new RuntimeApiRequestError(null, 503, "Content refresh failed"),
      isError: true,
      isLoading: false,
      label: "error",
      visibleState: "pages.artifacts.loadContentError",
    },
    {
      error: null,
      isError: false,
      isLoading: true,
      label: "loading",
      visibleState: "pages.artifacts.loadingContent",
    },
  ])(
    "withholds the quantity time label when same-profile cached content is $label",
    async ({ error, isError, isLoading, visibleState }) => {
      const causalCase = decisionQuantityCases[0];
      const response = makeDecisionQuantityContent(
        causalCase.kind,
        causalCase.profile,
        causalCase.preview,
      );
      setDecisionQuantityRouteData(
        causalCase.kind,
        causalCase.preview,
        causalCase.profile,
      );
      useArtifactContentMock.mockReturnValue({
        data: response,
        error,
        isError,
        isLoading,
      });

      await renderArtifactPage(
        `/artifacts/${DECISION_QUANTITY_ARTIFACT_ID}?tab=content&manifest_profile_sha256=${encodeURIComponent(causalCase.profile)}`,
      );

      expect(screen.getByText(visibleState)).toBeVisible();
      expect(
        screen.queryByTestId("artifact-quantity-epoch-nonreceipt"),
      ).not.toBeInTheDocument();
      expect(renderArtifactViewerMock).not.toHaveBeenCalled();
    },
  );

  it("updates the kind name on locale change for the same selected manifest", async () => {
    const previousLocale = window.localStorage.getItem(LOCALE_STORAGE_KEY);
    const previousLanguage = document.documentElement.lang;
    onTestFinished(() => {
      if (previousLocale === null) {
        window.localStorage.removeItem(LOCALE_STORAGE_KEY);
      } else {
        window.localStorage.setItem(LOCALE_STORAGE_KEY, previousLocale);
      }
      document.documentElement.lang = previousLanguage;
    });
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    const user = userEvent.setup();
    useArtifactManifestMock.mockReturnValue({
      ...DEFAULT_MANIFEST_QUERY_RESULT,
      data: {
        artifact: {
          ...DEFAULT_MANIFEST_QUERY_RESULT.data.artifact,
          kind: "lex.legal_report",
        },
      },
    });
    await renderArtifactPage(
      `/artifacts/artifact-1?tab=schema&manifest_profile_sha256=${DEFAULT_PROFILE}`,
      <SwitchToUkrainian />,
    );

    expect(screen.getByText("Legal report", { selector: "dd" })).toBeVisible();
    expect(screen.getByTestId("artifact-resolved-profile")).toHaveTextContent(
      DEFAULT_PROFILE,
    );
    await user.click(
      screen.getByRole("button", { name: "Switch to Ukrainian" }),
    );
    expect(
      screen.getByText("Юридичний звіт", { selector: "dd" }),
    ).toBeVisible();
    expect(screen.getByTestId("artifact-resolved-profile")).toHaveTextContent(
      DEFAULT_PROFILE,
    );
  });

  it.each([
    {
      label: "after a fresh read",
      isFetchedAfterMount: true,
      isError: false,
      isFetching: false,
      isPaused: false,
      isPlaceholderData: false,
      visible: true,
    },
    {
      label: "while refetching cached content",
      isFetchedAfterMount: true,
      isError: false,
      isFetching: true,
      isPaused: false,
      isPlaceholderData: false,
      visible: false,
    },
    {
      label: "after the current read errors",
      isFetchedAfterMount: true,
      isError: true,
      isFetching: false,
      isPaused: false,
      isPlaceholderData: false,
      visible: false,
    },
    {
      label: "while the read is paused",
      isFetchedAfterMount: true,
      isError: false,
      isFetching: false,
      isPaused: true,
      isPlaceholderData: false,
      visible: false,
    },
    {
      label: "while placeholder data is active",
      isFetchedAfterMount: true,
      isError: false,
      isFetching: false,
      isPaused: false,
      isPlaceholderData: true,
      visible: false,
    },
    {
      label: "before any post-mount fetch completes",
      isFetchedAfterMount: false,
      isError: false,
      isFetching: false,
      isPaused: false,
      isPlaceholderData: false,
      visible: false,
    },
  ])(
    "shows a decision-grade export only $label",
    async ({
      isFetchedAfterMount,
      isError,
      isFetching,
      isPaused,
      isPlaceholderData,
      visible,
    }) => {
      const exportRef = {
        artifact_id: "decision-grade-export-current",
        kind: "scientist.decision_grade_export",
        media_type: "application/json",
        manifest_profile_sha256: DEFAULT_PROFILE,
      };
      const currentCard = {
        confidence: "HIGH",
        decision_status: "valid",
        key_metrics: [],
        policy_summary: "Current owner projection",
        run_id: "current-export",
        verdict: "APPROVE",
      };
      const historicalPayload = {
        confidence: "LOW",
        run_id: "historical-export",
        verdict: "REVIEW",
      };
      useArtifactManifestMock.mockReturnValue({
        ...DEFAULT_MANIFEST_QUERY_RESULT,
        data: {
          artifact: {
            ...DEFAULT_MANIFEST_QUERY_RESULT.data.artifact,
            ...exportRef,
          },
        },
      });
      useArtifactContentMock.mockReturnValue({
        data: {
          artifact: {
            ...exportRef,
            canon_read_status: "not_evaluated",
            max_bytes: 65536,
            mode: "json",
            preview: {
              current_card: currentCard,
              payload: historicalPayload,
            },
            size_bytes: 1024,
            truncated: false,
          },
        },
        error: isError ? new Error("Current decision card read failed") : null,
        isFetchedAfterMount,
        isError,
        isFetching,
        isLoading: false,
        isPaused,
        isPlaceholderData,
      });

      await renderArtifactPage(
        `/artifacts/${exportRef.artifact_id}?tab=content&artifactRefKey=${encodeURIComponent(evidenceArtifactRefKey(exportRef))}`,
      );

      expect(Boolean(screen.queryByTestId("artifact-viewer"))).toBe(visible);
      expect(renderArtifactViewerMock).toHaveBeenCalledTimes(visible ? 1 : 0);
      const selectedViewerCalls = [
        [
          expect.objectContaining({
            kind: "scientist.decision_grade_export",
            preview: { current_card: currentCard, payload: historicalPayload },
          }),
        ],
      ];
      expect(renderArtifactViewerMock.mock.calls).toEqual(
        visible ? selectedViewerCalls : [],
      );
    },
  );

  it.each([
    { fresh: true, resolvedProfile: DEFAULT_PROFILE },
    { fresh: false, resolvedProfile: "common.unavailable" },
  ])(
    "uses the same exact selected candidate when the raw manifest refuses and freshness is $fresh",
    async ({ fresh, resolvedProfile }) => {
      const candidate = {
        artifact_id: `sha256:${"e".repeat(64)}`,
        manifest_profile_sha256: DEFAULT_PROFILE,
        kind: "scientist.decision_packet",
        media_type: "application/json",
      };
      const projection = {
        causal_projection_status: "reconciled",
        causal: { point_estimate: 7 },
      };
      useArtifactManifestMock.mockReturnValue({
        data: undefined,
        error: {
          status: 409,
          code: "authority_surface_admission_blocked",
          detail: "Raw view authority is unavailable",
        },
        isError: true,
        isFetching: false,
        isLoading: false,
      });
      useArtifactContentMock.mockReturnValue({
        data: {
          artifact: {
            ...candidate,
            mode: "json",
            canon_read_status: "declared_bytes_conformant",
            max_bytes: 65536,
            size_bytes: 1024,
            truncated: false,
            preview: null,
            decision_packet_preview: projection,
          },
        },
        isFetchedAfterMount: fresh,
        isError: false,
        isFetching: false,
        isLoading: false,
      });
      await renderArtifactPage(
        `/artifacts/${candidate.artifact_id}?tab=content&artifactRefKey=${encodeURIComponent(evidenceArtifactRefKey(candidate))}`,
      );
      expect(useArtifactContentMock).toHaveBeenCalledWith(
        candidate,
        expect.objectContaining({ candidateCausalPreview: "fallback" }),
      );
      const manifestErrorLabel = "pages.artifacts.loadManifestError";
      const visibleState = fresh
        ? await screen.findByTestId("artifact-viewer")
        : screen.getByText(manifestErrorLabel);
      const selectedViewerCalls = expect.arrayContaining([
        [
          expect.objectContaining({
            preview: projection,
            kind: "scientist.decision_packet",
          }),
        ],
      ]);
      const expectedViewerCalls = fresh ? selectedViewerCalls : [];

      expect(visibleState).toBeVisible();
      expect(Boolean(screen.queryByTestId("artifact-viewer"))).toBe(fresh);
      expect(Boolean(screen.queryByText(manifestErrorLabel))).toBe(!fresh);
      expect(
        screen.queryByTestId("bureaucratic-artifact-view"),
      ).not.toBeInTheDocument();
      expect(screen.getByTestId("artifact-resolved-profile")).toHaveTextContent(
        resolvedProfile,
      );
      expect(renderArtifactViewerMock.mock.calls).toEqual(expectedViewerCalls);
    },
  );

  it.each([404, 403])(
    "keeps readable manifest metadata when selected content returns %s",
    async (status) => {
      useArtifactContentMock.mockReturnValue({
        data: undefined,
        error: new RuntimeApiRequestError(
          null,
          status,
          "Selected content unavailable",
        ),
        isError: true,
        isLoading: false,
      });
      await renderArtifactPage();

      expect(screen.getByText("atlas", { selector: "dd" })).toBeVisible();
      expect(
        screen.getByText("pages.artifacts.loadContentError"),
      ).toBeVisible();
      expect(
        screen.getByText(
          status === 404
            ? "shared.ui.apiErrorAlert.missing.summary"
            : "shared.ui.apiErrorAlert.access.summary",
        ),
      ).toBeVisible();
      expect(screen.queryByTestId("artifact-viewer")).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("artifact-canon-read-status"),
      ).not.toBeInTheDocument();
    },
  );

  it("withdraws cached views during explicit manifest refusal and restores them after success", async () => {
    const user = userEvent.setup();
    const selectedRef = {
      artifact_id: "artifact-1",
      manifest_profile_sha256: DEFAULT_PROFILE,
    };
    const authRequested = vi.fn();
    let finishAuthRead!: () => void;
    const currentAuth = new Promise<void>((resolve) => {
      finishAuthRead = resolve;
    });
    server.use(
      http.get("*/api/v1/auth/me", async () => {
        authRequested();
        await currentAuth;
        return HttpResponse.json(TEST_AUTH_ME_RESPONSE);
      }),
    );

    const queryKey = ["fg44-controlled-manifest"] as const;
    const readManifest = vi
      .fn<() => Promise<typeof DEFAULT_MANIFEST_QUERY_RESULT.data>>()
      .mockResolvedValue(DEFAULT_MANIFEST_QUERY_RESULT.data);
    function useControlledManifestQuery() {
      return useQuery({ queryKey, queryFn: readManifest, retry: false });
    }
    useArtifactManifestMock.mockImplementation(useControlledManifestQuery);
    const { queryClient } = mountArtifactPage(
      `/artifacts/artifact-1?tab=content&manifest_profile_sha256=${encodeURIComponent(DEFAULT_PROFILE)}`,
    );
    try {
      await waitFor(() => expect(authRequested).toHaveBeenCalled());
      expect(useArtifactManifestMock).not.toHaveBeenCalled();
      expect(useArtifactContentMock).not.toHaveBeenCalled();
      expect(readManifest).not.toHaveBeenCalled();
      expect(screen.queryByTestId("artifact-page")).not.toBeInTheDocument();
    } finally {
      finishAuthRead();
    }
    expect(await screen.findByTestId("artifact-viewer")).toBeVisible();
    expect(screen.getByText("atlas", { selector: "dd" })).toBeVisible();
    expect(useArtifactManifestMock).toHaveBeenCalledWith(selectedRef);
    expect(useArtifactContentMock).toHaveBeenCalledWith(selectedRef, {
      enabled: true,
      maxBytes: 65536,
    });
    expect(readManifest).toHaveBeenCalledTimes(1);

    readManifest.mockRejectedValueOnce(
      new RuntimeApiRequestError(null, 403, "Selected manifest refused"),
    );
    await act(async () => {
      await queryClient.refetchQueries({ queryKey });
    });
    expect(queryClient.getQueryState(queryKey)).toMatchObject({
      data: DEFAULT_MANIFEST_QUERY_RESULT.data,
      status: "error",
    });
    const contentTab = screen.getByRole("button", {
      name: "pages.artifacts.content",
    });

    expect(
      await screen.findByText("pages.artifacts.loadManifestError"),
    ).toBeVisible();
    expect(
      screen.getByText("shared.ui.apiErrorAlert.access.summary"),
    ).toBeVisible();
    expect(
      screen.queryByText("atlas", { selector: "dd" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByTestId("artifact-resolved-profile"),
    ).not.toHaveTextContent(DEFAULT_PROFILE);
    expect(screen.queryByTestId("artifact-viewer")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("bureaucratic-artifact-view"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("artifact-profile-mismatch-manifest"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("artifact-profile-mismatch-content"),
    ).not.toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "pages.artifacts.schema" }),
    );
    expect(
      screen.queryByTestId("artifact-schema-canon-read-status"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("artifact-profile-mismatch-schema"),
    ).not.toBeInTheDocument();
    await user.click(
      screen.getByRole("button", { name: "pages.artifacts.lineage" }),
    );
    expect(
      screen.queryByText(/pages\.artifacts\.missingArtifacts/),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("artifact-profile-mismatch-lineage"),
    ).not.toBeInTheDocument();

    await act(async () => {
      await queryClient.refetchQueries({ queryKey });
    });
    await user.click(contentTab);
    expect(await screen.findByTestId("artifact-viewer")).toBeVisible();
    expect(
      screen.queryByText("pages.artifacts.loadManifestError"),
    ).not.toBeInTheDocument();
    expect(screen.getByText("atlas", { selector: "dd" })).toBeVisible();
    expect(screen.getByTestId("artifact-resolved-profile")).toHaveTextContent(
      DEFAULT_PROFILE,
    );
    expect(useArtifactManifestMock).toHaveBeenLastCalledWith(selectedRef);
    expect(useArtifactContentMock).toHaveBeenLastCalledWith(selectedRef, {
      enabled: true,
      maxBytes: 65536,
    });
    expect(readManifest).toHaveBeenCalledTimes(3);
  });

  it("renders content previews, related refs, and escalates preview size", async () => {
    const user = userEvent.setup();
    await renderArtifactPage();

    expect(screen.getByTestId("artifact-page")).toBeInTheDocument();
    expect(screen.getByText("pages.artifacts.title")).toBeInTheDocument();
    expect(screen.getByTestId("artifact-viewer")).toBeInTheDocument();
    expect(screen.getByTestId("artifact-canon-read-status")).toHaveTextContent(
      "not_evaluated",
    );
    expect(screen.getByRole("link", { name: "input" })).toHaveAttribute(
      "href",
      `/artifacts/related-1?tab=content&artifactRefKey=${encodeURIComponent(
        evidenceArtifactRefKey({
          artifact_id: "related-1",
          kind: "input",
          media_type: "application/json",
          manifest_profile_sha256: null,
        }),
      )}`,
    );

    await user.click(
      screen.getByRole("button", { name: "common.loadLargerPreview" }),
    );

    expect(useArtifactContentMock).toHaveBeenLastCalledWith(
      UNQUALIFIED_ARTIFACT_REF,
      {
        enabled: true,
        maxBytes: 262144,
      },
    );
    expect(renderArtifactViewerMock).toHaveBeenLastCalledWith({
      kind: "decision_packet",
      onViewChange: expect.any(Function),
      preview: {
        document_outline: [
          {
            section_id: "policy_answer",
            section_type: "policy",
            title: "Recommendation",
          },
        ],
        verdict: "APPROVE",
      },
      view: "default",
    });
  });

  it("renders only the typed selected marginal and keeps the generic preview diagnostic", async () => {
    const content = setDistributionalHistogramContent(
      validDistributionalHistogram,
    );
    await renderArtifactPage(selectedHistogramRoute());

    expect(screen.getByTestId("distributional-histogram")).toBeVisible();
    expect(screen.getByTestId("distributional-histogram")).toHaveTextContent(
      "roles.counterfactual",
    );
    expect(screen.getByTestId("distributional-histogram")).toHaveTextContent(
      "pages.artifacts.distributionalHistogram.pairedNotice",
    );
    expect(renderArtifactViewerMock).toHaveBeenCalledWith(
      expect.objectContaining({
        kind: "ir.discrete_distribution_summary",
        preview: content.artifact.preview,
      }),
    );
    expect(screen.getByTestId("artifact-viewer")).toBeInTheDocument();
  });

  it("shows the selected typed refusal and leaves the generic preview available", async () => {
    const refusal = {
      authority_scope: "descriptive_only",
      measurement_status: "not_measured",
      reason_code: "distribution_attempt_not_selected",
      role: null,
      slot_id: null,
      unit_id: null,
      unit: null,
      source_snapshot_ref: null,
      sample_size: null,
      weighting_mode: null,
      bins: [],
    };
    const content = setDistributionalHistogramContent(refusal);
    await renderArtifactPage(selectedHistogramRoute());

    expect(
      screen.getByTestId("distributional-histogram-status"),
    ).toHaveAttribute("data-measurement-status", "not_measured");
    expect(
      screen.getByTestId("distributional-histogram-status"),
    ).toHaveTextContent("reasonCodes.distribution_attempt_not_selected");
    expect(
      screen.queryByTestId("distributional-histogram"),
    ).not.toBeInTheDocument();
    expect(renderArtifactViewerMock).toHaveBeenCalledWith(
      expect.objectContaining({
        kind: "ir.discrete_distribution_summary",
        preview: content.artifact.preview,
      }),
    );
    expect(screen.getByTestId("artifact-viewer")).toBeInTheDocument();
  });

  it("does not chart bins found only in arbitrary preview metadata", async () => {
    const content = setDistributionalHistogramContent();
    await renderArtifactPage(selectedHistogramRoute());

    expect(
      screen.queryByTestId("distributional-histogram"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("distributional-histogram-status"),
    ).not.toBeInTheDocument();
    expect(renderArtifactViewerMock).toHaveBeenCalledWith(
      expect.objectContaining({
        kind: "ir.discrete_distribution_summary",
        preview: content.artifact.preview,
      }),
    );
    expect(screen.getByTestId("artifact-viewer")).toBeInTheDocument();
  });

  it("renders the real R3 typed content response when the selected manifest is denied", async () => {
    await installActualArtifactQueries();
    const manifestReads: Array<{ artifactId: string; profile: string | null }> =
      [];
    const contentReads: Array<{ artifactId: string; profile: string | null }> =
      [];
    server.use(
      http.get("*/api/v1/auth/me", () =>
        HttpResponse.json(TEST_AUTH_ME_RESPONSE),
      ),
      http.get("*/api/v1/artifacts/:artifactId", ({ params, request }) => {
        manifestReads.push({
          artifactId: String(params.artifactId),
          profile: new URL(request.url).searchParams.get(
            "manifest_profile_sha256",
          ),
        });
        return HttpResponse.json(R3_MANIFEST_REFUSAL, { status: 409 });
      }),
      http.get(
        "*/api/v1/artifacts/:artifactId/content",
        ({ params, request }) => {
          contentReads.push({
            artifactId: String(params.artifactId),
            profile: new URL(request.url).searchParams.get(
              "manifest_profile_sha256",
            ),
          });
          return HttpResponse.json(
            makeR3HistogramContent(R3_BASELINE_HISTOGRAM),
            { headers: { "Cache-Control": "no-store" } },
          );
        },
      ),
    );

    await renderArtifactPage(selectedR3HistogramRoute());

    expect(await screen.findByTestId("distributional-histogram")).toBeVisible();
    await waitFor(() => expect(manifestReads.length).toBeGreaterThan(0));
    expect(manifestReads).toEqual(
      expect.arrayContaining([
        {
          artifactId: R3_BASELINE_REF.artifact_id,
          profile: R3_BASELINE_REF.manifest_profile_sha256,
        },
      ]),
    );
    expect(contentReads).toEqual([
      {
        artifactId: R3_BASELINE_REF.artifact_id,
        profile: R3_BASELINE_REF.manifest_profile_sha256,
      },
    ]);
    expect(screen.getByTestId("artifact-candidate-histogram")).toBeVisible();
    expect(
      within(screen.getByTestId("artifact-candidate-histogram")).getByTestId(
        "time-semantics-epoch",
      ),
    ).toHaveTextContent("Epoch not established");
    expect(screen.getByTestId("distributional-histogram")).toHaveTextContent(
      "roles.baseline",
    );
    expect(screen.queryByTestId("artifact-viewer")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("artifact-canon-read-status"),
    ).not.toBeInTheDocument();
    expect(screen.getByText("pages.artifacts.loadManifestError")).toBeVisible();
  });

  it("withholds a typed histogram whose fresh response has a different profile", async () => {
    const mismatchedContent = artifactContentSchema.parse({
      ...makeR3HistogramContent(R3_BASELINE_HISTOGRAM),
      artifact: {
        ...makeR3HistogramContent(R3_BASELINE_HISTOGRAM).artifact,
        manifest_profile_sha256: `sha256:${"d".repeat(64)}`,
      },
    });
    const manifest = {
      artifact_id: R3_BASELINE_REF.artifact_id,
      byte_size: 2034,
      created_at: "2026-12-01T11:49:52Z",
      kind: R3_BASELINE_REF.kind,
      manifest_profile_sha256: R3_BASELINE_REF.manifest_profile_sha256,
      media_type: R3_BASELINE_REF.media_type,
      producer_component: "artifact-inspector",
      schema_name: "ir.discrete_distribution_summary",
      schema_version: "1.0",
    };
    useArtifactManifestMock.mockReturnValue({
      data: { artifact: manifest },
      dataUpdatedAt: 2,
      error: null,
      isError: false,
      isFetching: false,
      isLoading: false,
      refetch: vi.fn().mockResolvedValue({
        data: { artifact: manifest },
        dataUpdatedAt: 2,
        isError: false,
      }),
    });
    useArtifactContentMock.mockReturnValue({
      data: mismatchedContent,
      dataUpdatedAt: 2,
      error: null,
      isError: false,
      isFetching: false,
      isLoading: false,
      refetch: vi.fn().mockResolvedValue({
        data: mismatchedContent,
        dataUpdatedAt: 2,
        isError: false,
      }),
    });

    await renderArtifactPage(selectedR3HistogramRoute());

    expect(
      await screen.findByTestId("artifact-profile-mismatch-content"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("distributional-histogram"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("artifact-candidate-histogram"),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("artifact-viewer")).not.toBeInTheDocument();
  });

  it("withdraws cached measured bins during a same-scope success-to-refusal refresh", async () => {
    await installActualArtifactQueries();
    const user = userEvent.setup();
    const contentReads: number[] = [];
    let releaseRefusal!: () => void;
    const refusalGate = new Promise<void>((resolve) => {
      releaseRefusal = resolve;
    });
    server.use(
      http.get("*/api/v1/auth/me", () =>
        HttpResponse.json(TEST_AUTH_ME_RESPONSE),
      ),
      http.get("*/api/v1/artifacts/:artifactId", () =>
        HttpResponse.json(R3_MANIFEST_REFUSAL, { status: 409 }),
      ),
      http.get("*/api/v1/artifacts/:artifactId/content", async () => {
        const requestNumber = contentReads.length + 1;
        contentReads.push(requestNumber);
        if (requestNumber === 1) {
          return HttpResponse.json(
            makeR3HistogramContent(R3_BASELINE_HISTOGRAM),
            { headers: { "Cache-Control": "no-store" } },
          );
        }
        await refusalGate;
        return HttpResponse.json(
          makeR3HistogramContent(makeR3HistogramRefusal()),
          { headers: { "Cache-Control": "no-store" } },
        );
      }),
    );

    await renderArtifactPage(selectedR3HistogramRoute());
    expect(await screen.findByTestId("distributional-histogram")).toBeVisible();
    await user.click(
      screen.getByRole("button", { name: "pages.artifacts.schema" }),
    );
    await user.click(
      screen.getByRole("button", { name: "pages.artifacts.content" }),
    );
    await waitFor(() => expect(contentReads).toHaveLength(2));

    expect(
      screen.queryByTestId("distributional-histogram"),
    ).not.toBeInTheDocument();
    releaseRefusal();
    expect(
      await screen.findByTestId("distributional-histogram-status"),
    ).toHaveAttribute("data-measurement-status", "not_measured");
    expect(
      screen.queryByTestId("distributional-histogram"),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("artifact-viewer")).not.toBeInTheDocument();
  });

  it("cancels an in-flight read from the old role scope before accepting the new scope", async () => {
    await installActualArtifactQueries();
    let identityVersion: "analyst" | "reviewer" = "analyst";
    let holdReviewerIdentity = false;
    let releaseReviewerIdentity!: () => void;
    let announceReviewerRead!: () => void;
    const reviewerIdentityGate = new Promise<void>((resolve) => {
      releaseReviewerIdentity = resolve;
    });
    const reviewerIdentityRead = new Promise<void>((resolve) => {
      announceReviewerRead = resolve;
    });
    let releaseFirstContent!: () => void;
    const firstContentGate = new Promise<void>((resolve) => {
      releaseFirstContent = resolve;
    });
    const contentReads: Array<AbortSignal> = [];
    server.use(
      http.get("*/api/v1/auth/me", async () => {
        if (holdReviewerIdentity && identityVersion === "reviewer") {
          announceReviewerRead();
          await reviewerIdentityGate;
        }
        const identity =
          identityVersion === "reviewer"
            ? {
                ...TEST_AUTH_ME_RESPONSE,
                roles: ["analyst", "reviewer"],
                permissions: [
                  ...TEST_AUTH_ME_RESPONSE.permissions,
                  "evidence.audit",
                ],
              }
            : TEST_AUTH_ME_RESPONSE;
        return HttpResponse.json(identity);
      }),
      http.get("*/api/v1/artifacts/:artifactId", () =>
        HttpResponse.json(R3_MANIFEST_REFUSAL, { status: 409 }),
      ),
      http.get(
        "*/api/v1/artifacts/:artifactId/content",
        async ({ request }) => {
          contentReads.push(request.signal);
          if (contentReads.length === 1) {
            await firstContentGate;
            return HttpResponse.json(
              makeR3HistogramContent(R3_BASELINE_HISTOGRAM),
              { headers: { "Cache-Control": "no-store" } },
            );
          }
          return HttpResponse.json(
            makeR3HistogramContent(makeR3HistogramRefusal()),
            { headers: { "Cache-Control": "no-store" } },
          );
        },
      ),
    );

    const { queryClient } = mountArtifactPage(selectedR3HistogramRoute());
    await waitFor(() => expect(contentReads).toHaveLength(1));
    expect(
      screen.queryByTestId("distributional-histogram"),
    ).not.toBeInTheDocument();

    identityVersion = "reviewer";
    holdReviewerIdentity = true;
    let identityRefresh!: Promise<void>;
    act(() => {
      identityRefresh = queryClient.refetchQueries({
        exact: true,
        queryKey: queryKeys.authMe(),
      });
    });
    await reviewerIdentityRead;
    await waitFor(() => expect(contentReads[0]?.aborted).toBe(true));
    expect(
      screen.queryByTestId("distributional-histogram"),
    ).not.toBeInTheDocument();

    holdReviewerIdentity = false;
    releaseReviewerIdentity();
    await act(async () => identityRefresh);
    await waitFor(() => expect(contentReads).toHaveLength(2));
    expect(
      await screen.findByTestId("distributional-histogram-status"),
    ).toHaveAttribute("data-measurement-status", "not_measured");

    await act(async () => releaseFirstContent());
    expect(
      screen.queryByTestId("distributional-histogram"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByTestId("distributional-histogram-status"),
    ).toHaveAttribute("data-measurement-status", "not_measured");
  });

  it("shows validated reader and producer status from a predictive content response", async () => {
    const parsedResponse = artifactContentSchema.parse(
      predictiveCoverageApiResponseFixture,
    );
    const artifactId = parsedResponse.artifact.artifact_id;
    const profile = parsedResponse.artifact.manifest_profile_sha256;
    useArtifactManifestMock.mockReturnValue({
      data: {
        artifact: {
          artifact_id: artifactId,
          byte_size: parsedResponse.artifact.size_bytes,
          created_at: "2026-02-11T12:00:00Z",
          kind: parsedResponse.artifact.kind,
          manifest_profile_sha256: profile,
          media_type: parsedResponse.artifact.media_type,
          producer_component: "artifact-inspector",
          schema_name: "ir.backtest_report",
          schema_version: "1.0",
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useArtifactContentMock.mockReturnValue({
      data: parsedResponse,
      error: null,
      isError: false,
      isLoading: false,
    });

    await renderArtifactPage(`/artifacts/${artifactId}?tab=content`);

    expect(screen.getByTestId("artifact-canon-read-status")).toHaveTextContent(
      "declared_bytes_conformant",
    );
    const diagnostic = screen.getByTestId(
      "artifact-predictive-coverage-diagnostic",
    );
    expect(diagnostic).toHaveTextContent("limited");
    expect(diagnostic).toHaveTextContent("reader_materialized");
    expect(diagnostic).toHaveTextContent("not_established");
    expect(diagnostic).toHaveTextContent(
      "promotion, publication, policy_selection, causal_effect_claim",
    );
    expect(renderArtifactViewerMock).toHaveBeenCalledWith(
      expect.objectContaining({ preview: parsedResponse.artifact.preview }),
    );
  });

  it.each([
    ["mode", "text", "application/json"],
    ["media type", "json", "text/plain"],
  ] as const)(
    "withholds predictive previews when the selected source %s is not JSON",
    async (_label, mode, mediaType) => {
      const parsed = artifactContentSchema.parse(
        predictiveCoverageApiResponseFixture,
      );
      const content = structuredClone(parsed.artifact);
      const contentRecord = mutableRecord(content);
      contentRecord.mode = mode;
      contentRecord.media_type = mediaType;
      const manifest = {
        artifact_id: content.artifact_id,
        byte_size: content.size_bytes,
        created_at: "2026-02-11T12:00:00Z",
        kind: content.kind,
        manifest_profile_sha256: content.manifest_profile_sha256,
        media_type: mediaType,
        producer_component: "artifact-inspector",
        schema_name: "ir.backtest_report",
        schema_version: "1.0",
      };

      useArtifactManifestMock.mockReturnValue({
        data: { artifact: manifest },
        error: null,
        isError: false,
        isLoading: false,
      });
      useArtifactContentMock.mockReturnValue({
        data: { artifact: content },
        error: null,
        isError: false,
        isLoading: false,
      });

      await renderArtifactPage(`/artifacts/${content.artifact_id}?tab=content`);

      expect(
        screen.getByTestId("artifact-profile-mismatch-content"),
      ).toBeInTheDocument();
      expect(
        screen.queryByTestId("artifact-predictive-coverage-diagnostic"),
      ).not.toBeInTheDocument();
      expect(screen.queryByTestId("artifact-viewer")).not.toBeInTheDocument();
    },
  );

  it("withholds a schema response whose schema version differs from the manifest", async () => {
    const schema = {
      artifact_id: "artifact-1",
      canon_read_status: "not_evaluated",
      kind: "decision_packet",
      media_type: "application/json",
      manifest_profile_sha256: DEFAULT_PROFILE,
      schema_name: "decision",
      schema_version: "2.0.0",
      top_level_keys: ["summary", "verdict"],
    };
    useArtifactSchemaMock.mockReturnValue({
      data: { schema },
      error: null,
      isError: false,
      isLoading: false,
    });

    await renderArtifactPage("/artifacts/artifact-1?tab=schema");

    expect(
      screen.getByTestId("artifact-profile-mismatch-schema"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("artifact-schema-canon-read-status"),
    ).not.toBeInTheDocument();
  });

  it("renders schema keys and lineage warnings across tabs", async () => {
    const user = userEvent.setup();
    await renderArtifactPage("/artifacts/artifact-1?tab=schema");

    expect(screen.getByText("summary")).toBeInTheDocument();
    expect(screen.getByText("verdict")).toBeInTheDocument();
    expect(
      screen.getByTestId("artifact-schema-canon-read-status"),
    ).toHaveTextContent("not_evaluated");

    await user.click(
      screen.getByRole("button", { name: "pages.artifacts.lineage" }),
    );

    expect(
      screen.getByText(
        'pages.artifacts.missingArtifacts:{"artifacts":"missing-1"}',
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        'pages.artifacts.corruptedArtifacts:{"artifacts":"corrupted-1"}',
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId("lineage-related-materials")).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });

  it("passes the reading view mode through artifact search params", async () => {
    await renderArtifactPage("/artifacts/artifact-1?tab=content&view=reading");

    expect(renderArtifactViewerMock).toHaveBeenLastCalledWith({
      kind: "decision_packet",
      onViewChange: expect.any(Function),
      preview: {
        document_outline: [
          {
            section_id: "policy_answer",
            section_type: "policy",
            title: "Recommendation",
          },
        ],
        verdict: "APPROVE",
      },
      view: "reading",
    });
  });

  async function renderModelComparison(mode: string) {
    const kind = "scientist.llm_model_adjudication";
    const actionDisagreementMode = [
      "contested",
      "different-actions",
      "different-actions-missing-action",
      "different-actions-reversed",
      "different-actions-tampered",
      "different-actions-normalized",
      "top-contested",
      "top-fail-contested",
      "invalid-action",
      "mistyped-action",
      "unicode-casefold",
      "python-whitespace",
    ].includes(mode);
    const normalizedActionMode = mode === "different-actions-normalized";
    const unicodeCasefoldMode = mode === "unicode-casefold";
    const pythonWhitespaceMode = mode === "python-whitespace";
    const accentTamperedMode = mode === "accent-tampered";
    const base = DEFAULT_MANIFEST_QUERY_RESULT.data.artifact;
    const manifest = {
      ...base,
      kind,
      schema_name: "polisyos.scientist.LLMModelAdjudication",
      schema_version: "1.0",
    };
    useArtifactManifestMock.mockReturnValue({
      ...DEFAULT_MANIFEST_QUERY_RESULT,
      data: { artifact: manifest },
    });
    const profiles = ["primary", "secondary"].map((profile_id, i) => {
      const failed =
        ["partial", "top-partial", "top-fail-partial"].includes(mode) &&
        i === 1;
      const evaluatorOutcome = failed
        ? null
        : mode === "top-evaluator-reject" && i === 0
          ? "REJECT"
          : mode === "top-evaluator-needs-revision" && i === 0
            ? "NEEDS_REVISION"
            : mode === "top-evaluator-stop-budget" && i === 0
              ? "STOP_BUDGET"
              : mode === "top-pass-evaluator-contested" && i === 1
                ? "REJECT"
                : mode === "contested" && i === 1
                  ? "REJECT"
                  : "APPROVE";
      return {
        profile_id,
        model_id: "model-" + String(i),
        model_variant_id: "variant-" + String(i),
        profile_fingerprint: "sha256:" + String(i + 1).repeat(64),
        outcome: failed ? "failed" : "completed",
        verdict: evaluatorOutcome,
        bundle_readback:
          failed || (mode === "missing-readback" && i === 1)
            ? "not_established"
            : "matched",
        bundle_ref: failed
          ? null
          : {
              artifact_id: "sha256:" + String(i + 3).repeat(64),
              kind: "ir.trinity_bundle",
              media_type: "application/json",
              manifest_profile_sha256: DEFAULT_PROFILE,
            },
      };
    });
    const failMode = [
      "top-fail",
      "top-fail-partial",
      "top-fail-contested",
      "top-evaluator-reject",
      "top-evaluator-needs-revision",
      "top-evaluator-stop-budget",
    ].includes(mode);
    const evaluatorFailureMode = [
      "top-evaluator-reject",
      "top-evaluator-needs-revision",
      "top-evaluator-stop-budget",
    ].includes(mode);
    const unresolvedMode = mode === "top-not-established";
    const partialMode = ["partial", "top-partial", "top-fail-partial"].includes(
      mode,
    );
    const contestedMode =
      actionDisagreementMode ||
      [
        "contested",
        "invented-disagreement",
        "top-contested",
        "top-fail-contested",
      ].includes(mode);
    const topStatus = failMode
      ? "fail"
      : unresolvedMode
        ? "not_established"
        : partialMode
          ? "partial"
          : contestedMode
            ? "contested"
            : "pass";
    const compositionStatus =
      mode === "legacy"
        ? undefined
        : contestedMode
          ? "contested"
          : partialMode || unresolvedMode
            ? "partial"
            : "complete";
    const variantCompletionStatus =
      mode === "legacy" ? undefined : partialMode ? "partial" : "complete";
    const selectionBindingStatus =
      mode === "legacy"
        ? undefined
        : unresolvedMode
          ? "not_established"
          : "reconciled";
    const rosterBindingStatus = mode === "legacy" ? undefined : "reconciled";
    const selectedOutcome =
      mode === "legacy"
        ? undefined
        : unresolvedMode
          ? null
          : mode === "top-evaluator-reject"
            ? "REJECT"
            : mode === "top-evaluator-needs-revision"
              ? "NEEDS_REVISION"
              : mode === "top-evaluator-stop-budget"
                ? "STOP_BUDGET"
                : "APPROVE";
    const adjudicationSupportStatus =
      mode === "legacy"
        ? "selected_claims_supported"
        : failMode && !evaluatorFailureMode
          ? "unsupported_claims_present"
          : unresolvedMode
            ? "not_established"
            : "references_present";
    const decisionStatus =
      mode === "legacy"
        ? undefined
        : unresolvedMode
          ? "not_established"
          : evaluatorFailureMode
            ? "not_established"
            : partialMode
              ? "partial"
              : contestedMode
                ? "adjudicated"
                : "selected_without_disagreement";
    const preview = {
      schema_version: "policyos.scientist.llm_model_adjudication.v1",
      authority_effect: mode === "legacy" ? undefined : "none",
      status: topStatus,
      composition_status: compositionStatus,
      variant_completion_status: variantCompletionStatus,
      selection_binding_status: selectionBindingStatus,
      roster_binding_status: rosterBindingStatus,
      support_status: adjudicationSupportStatus,
      selected_evaluator_outcome: selectedOutcome,
      selected_variant_id: mode === "legacy" ? undefined : "variant-0",
      decision:
        mode === "legacy"
          ? undefined
          : {
              status: decisionStatus,
              composition_status: compositionStatus,
              variant_completion_status: variantCompletionStatus,
              selection_binding_status: selectionBindingStatus,
              roster_binding_status: rosterBindingStatus,
              support_status: adjudicationSupportStatus,
              selected_evaluator_outcome: selectedOutcome,
              selected_variant_id: "variant-0",
            },
      disagreements:
        [
          "invented-disagreement",
          "contested",
          "top-contested",
          "top-fail-contested",
        ].includes(mode) || actionDisagreementMode
          ? [{ code: "multi_model_policy_disagreement" }]
          : [],
      variant_claims: profiles.map((row, i) => {
        const action = unicodeCasefoldMode
          ? i === 0
            ? "Straße ß ẞ ς σ École Їжа Ꭰ ꭰ ı"
            : "universal_grant"
          : pythonWhitespaceMode
            ? i === 0
              ? "\u001cTargeted\u00a0Credit\u001cGrant\u001f"
              : "universal_grant"
            : accentTamperedMode
              ? i === 0
                ? "Café"
                : "Cafe"
              : normalizedActionMode
                ? i === 0
                  ? "  TARGETED   CREDIT  "
                  : "Universal   Grant"
                : actionDisagreementMode
                  ? i === 0
                    ? "targeted_credit"
                    : "universal_grant"
                  : "maintain";
        const signature = unicodeCasefoldMode
          ? i === 0
            ? "strasse ss ss σ σ école їжа Ꭰ Ꭰ ı"
            : "universal_grant"
          : pythonWhitespaceMode
            ? i === 0
              ? "targeted credit grant"
              : "universal_grant"
            : accentTamperedMode
              ? "café"
              : normalizedActionMode
                ? i === 0
                  ? "targeted credit"
                  : "universal grant"
                : actionDisagreementMode
                  ? i === 0
                    ? "targeted_credit"
                    : "universal_grant"
                  : "maintain";
        const policyAction =
          mode === "different-actions-missing-action" && i === 1
            ? null
            : mode === "invalid-action" && i === 1
              ? ""
              : mode === "mistyped-action" && i === 1
                ? 42
                : mode === "different-actions-tampered" && i === 1
                  ? "targeted_credit"
                  : action;
        return {
          model_variant_id: row.model_variant_id,
          variant_ref: {
            model_variant_id: row.model_variant_id,
            trinity_bundle_ref:
              mode === "wrong-bundle" && i === 1
                ? "sha256:" + "c".repeat(64)
                : row.bundle_ref?.artifact_id,
          },
          major_recommendations: [{ signature, policy_action: policyAction }],
          model: mode === "forged" && i === 1 ? "wrong-model" : row.model_id,
          status: row.outcome,
          verdict: row.verdict,
          completion_status:
            mode === "legacy"
              ? undefined
              : partialMode && i === 1
                ? "incomplete"
                : "complete",
          selected_for_workflow:
            mode === "legacy" ? undefined : !unresolvedMode && i === 0,
        };
      }),
      profile_comparison: {
        schema_version: "polisyos.scientist.llm_profile_comparison.v1",
        status:
          [
            "top-evaluator-reject",
            "top-evaluator-needs-revision",
            "top-pass-evaluator-contested",
            "false-dispute",
            "invented-disagreement",
            "top-contested",
            "top-fail-contested",
            "contested",
          ].includes(mode) || actionDisagreementMode
            ? "contested"
            : partialMode ||
                mode === "missing-readback" ||
                mode === "top-evaluator-stop-budget"
              ? "partial"
              : "complete",
        selection_basis: "explicit_user_selected_profiles",
        authority_effect: "none",
        profiles:
          mode === "different-actions-reversed"
            ? [...profiles].reverse()
            : profiles,
      },
    };
    useArtifactContentMock.mockReturnValue({
      data: {
        artifact: {
          artifact_id: base.artifact_id,
          kind,
          media_type: "application/json",
          manifest_profile_sha256:
            mode === "other-profile"
              ? "sha256:" + "6".repeat(64)
              : DEFAULT_PROFILE,
          max_bytes: 65536,
          mode: "json",
          canon_read_status: "not_evaluated",
          preview,
          size_bytes: 1024,
          truncated: mode === "truncated",
        },
      },
      error: null,
      isLoading: false,
      isError: false,
      isFetching: mode === "reading",
    });
    await renderArtifactPage(
      `/artifacts/artifact-1?tab=content&manifest_profile_sha256=${encodeURIComponent(DEFAULT_PROFILE)}`,
    );
    return screen.queryByTestId("artifact-profile-comparison");
  }

  it.each([
    "forged",
    "truncated",
    "other-profile",
    "reading",
    "wrong-bundle",
    "missing-readback",
    "false-dispute",
    "invented-disagreement",
  ])("withholds an unverifiable comparison (%s)", async (mode) => {
    expect(await renderModelComparison(mode)).not.toBeInTheDocument();
  });
  it.each(["complete", "partial", "contested", "different-actions"])(
    "renders a scoped non-authorizing profile comparison (%s)",
    async (mode) => {
      const comparison = await renderModelComparison(mode);
      const expectedComparisonStatus =
        mode === "different-actions" ? "contested" : mode;
      const expectedOutcome =
        mode === "partial"
          ? "failed"
          : mode === "contested"
            ? "REJECT"
            : "APPROVE";
      expect(comparison).toHaveAttribute(
        "data-comparison-status",
        expectedComparisonStatus,
      );
      expect(comparison).toHaveTextContent("primary");
      expect(comparison).toHaveTextContent("secondary");
      expect(comparison).toHaveTextContent(expectedOutcome);
    },
  );

  it("shows each producer candidate action with its reconciled profile", async () => {
    const comparison = await renderModelComparison("different-actions");
    const rows = within(comparison!).getAllByTestId(
      "artifact-profile-comparison-row",
    );

    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("primary");
    expect(rows[0]).toHaveTextContent("APPROVE");
    expect(rows[0]).toHaveTextContent(
      "pages.artifacts.profileComparison.candidateAction",
    );
    expect(rows[0]).toHaveTextContent("targeted_credit");
    expect(rows[0]).not.toHaveTextContent("universal_grant");
    const primaryText = rows[0].textContent ?? "";
    expect(primaryText.indexOf("APPROVE")).toBeLessThan(
      primaryText.indexOf("targeted_credit"),
    );
    expect(rows[1]).toHaveTextContent("secondary");
    expect(rows[1]).toHaveTextContent("APPROVE");
    expect(rows[1]).toHaveTextContent("universal_grant");
    expect(rows[1]).not.toHaveTextContent("targeted_credit");
    expect(comparison).toHaveTextContent(
      "pages.artifacts.profileComparison.disagreementReason",
    );
    expect(comparison).toHaveTextContent(
      "pages.artifacts.profileComparison.scope",
    );
    expect(within(comparison!).queryByRole("button")).not.toBeInTheDocument();
    expect(within(comparison!).queryByRole("link")).not.toBeInTheDocument();
  });

  it("keeps candidate actions with their profiles when response order changes", async () => {
    const comparison = await renderModelComparison(
      "different-actions-reversed",
    );
    const rows = within(comparison!).getAllByTestId(
      "artifact-profile-comparison-row",
    );

    expect(rows[0]).toHaveTextContent("secondary");
    expect(rows[0]).toHaveTextContent("universal_grant");
    expect(rows[0]).not.toHaveTextContent("targeted_credit");
    expect(rows[1]).toHaveTextContent("primary");
    expect(rows[1]).toHaveTextContent("targeted_credit");
    expect(rows[1]).not.toHaveTextContent("universal_grant");
  });

  it("does not infer a missing typed action from its retained signature", async () => {
    const comparison = await renderModelComparison(
      "different-actions-missing-action",
    );
    const rows = within(comparison!).getAllByTestId(
      "artifact-profile-comparison-row",
    );

    expect(rows[0]).toHaveTextContent("targeted_credit");
    expect(rows[1]).toHaveTextContent(
      "pages.artifacts.profileComparison.candidateActionUnavailable",
    );
    expect(rows[1]).not.toHaveTextContent("universal_grant");
    expect(comparison).toHaveTextContent(
      "pages.artifacts.profileComparison.disagreementReason",
    );
  });

  it("withholds only a display action that no longer matches its signature", async () => {
    const comparison = await renderModelComparison(
      "different-actions-tampered",
    );
    const rows = within(comparison!).getAllByTestId(
      "artifact-profile-comparison-row",
    );

    expect(comparison).toHaveAttribute("data-comparison-status", "contested");
    expect(rows[0]).toHaveTextContent("targeted_credit");
    expect(rows[1]).toHaveTextContent(
      "pages.artifacts.profileComparison.candidateActionUnavailable",
    );
    expect(rows[1]).not.toHaveTextContent("targeted_credit");
    expect(rows[1]).not.toHaveTextContent("universal_grant");
  });

  it.each(["invalid-action", "mistyped-action"])(
    "keeps comparison while withholding a %s display action",
    async (mode) => {
      const comparison = await renderModelComparison(mode);
      const rows = within(comparison!).getAllByTestId(
        "artifact-profile-comparison-row",
      );

      expect(comparison).toHaveAttribute("data-comparison-status", "contested");
      expect(rows[0]).toHaveTextContent("targeted_credit");
      expect(rows[1]).toHaveTextContent(
        "pages.artifacts.profileComparison.candidateActionUnavailable",
      );
      expect(rows[1]).not.toHaveTextContent("universal_grant");
    },
  );

  it("accepts producer action casing and whitespace normalization", async () => {
    const comparison = await renderModelComparison(
      "different-actions-normalized",
    );
    const rows = within(comparison!).getAllByTestId(
      "artifact-profile-comparison-row",
    );

    expect(rows[0].textContent).toContain("TARGETED   CREDIT");
    expect(rows[1].textContent).toContain("Universal   Grant");
    expect(rows[1]).not.toHaveTextContent(
      "pages.artifacts.profileComparison.candidateActionUnavailable",
    );
  });

  it("matches producer full case folding for German, Greek, accented, Ukrainian, Cherokee, and dotless i text", async () => {
    const comparison = await renderModelComparison("unicode-casefold");
    const rows = within(comparison!).getAllByTestId(
      "artifact-profile-comparison-row",
    );

    expect(rows[0].textContent).toContain("Straße ß ẞ ς σ École Їжа Ꭰ ꭰ ı");
    expect(rows[0]).not.toHaveTextContent(
      "pages.artifacts.profileComparison.candidateActionUnavailable",
    );
    expect(rows[1]).toHaveTextContent("universal_grant");
  });

  it("matches Python whitespace normalization and trims only producer whitespace at the edges", async () => {
    const comparison = await renderModelComparison("python-whitespace");
    const rows = within(comparison!).getAllByTestId(
      "artifact-profile-comparison-row",
    );

    expect(rows[0].textContent).toContain("Targeted\u00a0Credit\u001cGrant");
    expect(rows[0].textContent).not.toContain("\u001cTargeted");
    expect(rows[0].textContent).not.toContain("Grant\u001f");
    expect(rows[0]).not.toHaveTextContent(
      "pages.artifacts.profileComparison.candidateActionUnavailable",
    );
  });

  it("does not erase accent distinctions while matching casefolded actions", async () => {
    const comparison = await renderModelComparison("accent-tampered");
    const rows = within(comparison!).getAllByTestId(
      "artifact-profile-comparison-row",
    );

    expect(comparison).toHaveAttribute("data-comparison-status", "complete");
    expect(rows[0]).toHaveTextContent("Café");
    expect(rows[1]).toHaveTextContent(
      "pages.artifacts.profileComparison.candidateActionUnavailable",
    );
    expect(rows[1]).not.toHaveTextContent("Cafe");
  });

  it("keeps a complete comparison when producer candidate actions match", async () => {
    const comparison = await renderModelComparison("complete");
    const rows = within(comparison!).getAllByTestId(
      "artifact-profile-comparison-row",
    );

    expect(comparison).toHaveAttribute("data-comparison-status", "complete");
    expect(rows[0]).toHaveTextContent("maintain");
    expect(rows[1]).toHaveTextContent("maintain");
    expect(comparison).not.toHaveTextContent(
      "pages.artifacts.profileComparison.disagreementReason",
    );
  });

  it.each([
    ["top-fail", "fail"],
    ["top-fail-partial", "fail"],
    ["top-fail-contested", "fail"],
    ["top-evaluator-reject", "fail"],
    ["top-evaluator-needs-revision", "fail"],
    ["top-evaluator-stop-budget", "fail"],
    ["top-pass-evaluator-contested", "pass"],
    ["top-not-established", "not_established"],
    ["top-partial", "partial"],
    ["top-contested", "contested"],
  ])("preserves model adjudication status (%s)", async (mode, status) => {
    const comparison = await renderModelComparison(mode);
    const evaluatorOutcomeByMode: Record<string, string | undefined> = {
      "top-evaluator-reject": "REJECT",
      "top-evaluator-needs-revision": "NEEDS_REVISION",
      "top-evaluator-stop-budget": "STOP_BUDGET",
    };
    const evaluatorOutcome = evaluatorOutcomeByMode[mode];
    const expectedStatusMessage = evaluatorOutcome
      ? evaluatorOutcome
      : status === "fail"
        ? "pages.artifacts.profileComparison.blocked"
        : status === "not_established"
          ? "pages.artifacts.profileComparison.unavailable"
          : "primary";
    expect(comparison).toHaveAttribute("data-adjudication-status", status);
    expect(comparison).toHaveAttribute(
      "data-comparison-status",
      mode === "top-evaluator-stop-budget" ||
        mode === "top-partial" ||
        mode === "top-fail-partial"
        ? "partial"
        : mode === "top-evaluator-reject" ||
            mode === "top-evaluator-needs-revision" ||
            mode === "top-pass-evaluator-contested" ||
            mode === "top-fail-contested" ||
            mode === "top-contested"
          ? "contested"
          : "complete",
    );
    expect(comparison).toHaveAttribute(
      "data-adjudication-composition-status",
      mode === "top-fail-partial" || mode === "top-partial"
        ? "partial"
        : mode === "top-fail-contested" || mode === "top-contested"
          ? "contested"
          : mode === "top-not-established"
            ? "partial"
            : "complete",
    );
    expect(comparison).toHaveAttribute(
      "data-variant-completion-status",
      mode === "top-partial" || mode === "top-fail-partial"
        ? "partial"
        : "complete",
    );
    expect(comparison).toHaveAttribute(
      "data-selection-binding-status",
      mode === "top-not-established" ? "not_established" : "reconciled",
    );
    expect(comparison).toHaveAttribute(
      "data-roster-binding-status",
      "reconciled",
    );
    expect(
      comparison?.getAttribute("data-selected-evaluator-outcome") ?? null,
    ).toBe(
      mode === "top-not-established" ? null : (evaluatorOutcome ?? "APPROVE"),
    );
    expect(comparison).toHaveAttribute(
      "data-support-status",
      status === "fail"
        ? evaluatorOutcome
          ? "references_present"
          : "unsupported_claims_present"
        : mode === "top-not-established"
          ? "not_established"
          : "references_present",
    );
    expect(comparison).toHaveTextContent(expectedStatusMessage);
    expect(
      comparison?.textContent?.includes(
        "pages.artifacts.profileComparison.blocked",
      ),
    ).toBe(status === "fail" && evaluatorOutcome === undefined);
  });

  it("keeps reading v1 comparisons without the newer status axes", async () => {
    const comparison = await renderModelComparison("legacy");
    expect(comparison).toHaveAttribute("data-adjudication-status", "pass");
    expect(comparison).not.toHaveAttribute("data-variant-completion-status");
    expect(comparison).not.toHaveAttribute("data-selection-binding-status");
  });

  it("uses the exact selected profile for manifest and content reads", async () => {
    const profile = `sha256:${"a".repeat(64)}`;
    useArtifactManifestMock.mockReturnValue({
      data: {
        artifact: {
          artifact_id: "artifact-1",
          byte_size: 1024,
          created_at: "2026-03-10T09:00:00Z",
          kind: "decision_packet",
          manifest_profile_sha256: profile,
          media_type: "application/json",
          producer_component: "atlas",
          schema_name: "decision",
          schema_version: "1.0.0",
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    await renderArtifactPage(
      `/artifacts/artifact-1?tab=content&manifest_profile_sha256=${encodeURIComponent(profile)}`,
    );

    const selectedRef = {
      artifact_id: "artifact-1",
      manifest_profile_sha256: profile,
    };
    expect(useArtifactManifestMock).toHaveBeenCalledWith(selectedRef);
    expect(useArtifactContentMock).toHaveBeenCalledWith(selectedRef, {
      enabled: true,
      maxBytes: 65536,
    });
    expect(useArtifactSchemaMock).toHaveBeenCalledWith(selectedRef, false);
    expect(useArtifactLineageMock).toHaveBeenCalledWith(selectedRef, false);
    expect(screen.getByTestId("bureaucratic-artifact-view")).toHaveTextContent(
      JSON.stringify(selectedRef),
    );
    expect(
      screen.getByTestId("artifact-reference-selection"),
    ).toHaveTextContent(profile);
    expect(screen.getByTestId("artifact-resolved-profile")).toHaveTextContent(
      profile,
    );
  });

  it("propagates the exact full selected ref through every consumer hook", async () => {
    const selectedRef = {
      artifact_id: "artifact-1",
      kind: "decision_packet",
      media_type: "application/json",
      manifest_profile_sha256: DEFAULT_PROFILE,
    };

    await renderArtifactPage(
      `/artifacts/artifact-1?tab=content&artifactRefKey=${encodeURIComponent(evidenceArtifactRefKey(selectedRef))}`,
    );

    expect(useArtifactManifestMock).toHaveBeenCalledWith(selectedRef);
    expect(useArtifactContentMock).toHaveBeenCalledWith(selectedRef, {
      enabled: true,
      maxBytes: 65536,
    });
    expect(useArtifactSchemaMock).toHaveBeenCalledWith(selectedRef, false);
    expect(useArtifactLineageMock).toHaveBeenCalledWith(selectedRef, false);
    expect(screen.getByTestId("artifact-viewer")).toBeInTheDocument();
  });

  it.each([
    ["malformed", "manifest_profile_sha256=unknown"],
    [
      "conflicting duplicates",
      `manifest_profile_sha256=sha256:${"a".repeat(64)}&manifest_profile_sha256=sha256:${"b".repeat(64)}`,
    ],
    [
      "duplicate identical selectors",
      `manifest_profile_sha256=sha256:${"a".repeat(64)}&manifest_profile_sha256=sha256:${"a".repeat(64)}`,
    ],
    [
      "duplicate identical full refs",
      `artifactRefKey=${encodeURIComponent(evidenceArtifactRefKey(DEFAULT_ARTIFACT_REF))}&artifactRefKey=${encodeURIComponent(evidenceArtifactRefKey(DEFAULT_ARTIFACT_REF))}`,
    ],
    [
      "conflicting duplicate full refs",
      `artifactRefKey=${encodeURIComponent(evidenceArtifactRefKey(DEFAULT_ARTIFACT_REF))}&artifactRefKey=${encodeURIComponent(evidenceArtifactRefKey({ ...DEFAULT_ARTIFACT_REF, kind: "other.kind" }))}`,
    ],
  ])(
    "refuses %s profile selection instead of choosing a query value",
    async (_label, query) => {
      await renderArtifactPage(`/artifacts/artifact-1?tab=content&${query}`);

      expect(
        screen.getByTestId("artifact-profile-invalid-selection"),
      ).toBeInTheDocument();
      expect(useArtifactManifestMock).toHaveBeenCalledWith(undefined);
      expect(useArtifactContentMock).toHaveBeenCalledWith(undefined, {
        enabled: true,
        maxBytes: 65536,
      });
      expect(useArtifactSchemaMock).toHaveBeenCalledWith(undefined, false);
      expect(useArtifactLineageMock).toHaveBeenCalledWith(undefined, false);
      expect(screen.queryByTestId("artifact-viewer")).not.toBeInTheDocument();
    },
  );

  it.each([
    ["schema", "summary"],
    ["lineage", 'pages.artifacts.missingArtifacts:{"artifacts":"missing-1"}'],
  ] as const)(
    "withholds stale %s data for malformed profile selection",
    async (tab, staleResult) => {
      await renderArtifactPage(
        `/artifacts/artifact-1?tab=${tab}&manifest_profile_sha256=unknown`,
      );

      expect(useArtifactManifestMock).toHaveBeenCalledWith(undefined);
      expect(useArtifactContentMock).toHaveBeenCalledWith(undefined, {
        enabled: false,
        maxBytes: 65536,
      });
      expect(useArtifactSchemaMock).toHaveBeenCalledWith(
        undefined,
        tab === "schema",
      );
      expect(useArtifactLineageMock).toHaveBeenCalledWith(
        undefined,
        tab === "lineage",
      );
      expect(screen.queryByText(staleResult)).not.toBeInTheDocument();
      expect(
        screen.getByTestId("artifact-profile-invalid-selection"),
      ).toBeInTheDocument();
    },
  );

  it("refuses a response whose selected manifest profile differs", async () => {
    const selectedProfile = `sha256:${"a".repeat(64)}`;
    const responseProfile = `sha256:${"b".repeat(64)}`;
    useArtifactContentMock.mockReturnValue({
      data: {
        artifact: {
          artifact_id: "artifact-1",
          manifest_profile_sha256: responseProfile,
          kind: "decision_packet",
          max_bytes: 65536,
          media_type: "application/json",
          mode: "json",
          canon_read_status: "not_evaluated",
          decision_packet_preview: { verdict: "APPROVE" },
          preview: { verdict: "APPROVE" },
          size_bytes: 2048,
          truncated: false,
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });

    await renderArtifactPage(
      `/artifacts/artifact-1?tab=content&manifest_profile_sha256=${encodeURIComponent(selectedProfile)}`,
    );

    expect(
      screen.getByTestId("artifact-profile-mismatch-content"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("artifact-viewer")).not.toBeInTheDocument();
  });

  it("keeps an unqualified request distinct from the reader-resolved default view", async () => {
    await renderArtifactPage("/artifacts/artifact-1?tab=content");

    expect(
      screen.getByTestId("artifact-reference-selection"),
    ).toHaveTextContent("pages.artifacts.profileUnqualified");
    expect(screen.getByTestId("artifact-resolved-profile")).toHaveTextContent(
      DEFAULT_PROFILE,
    );
    expect(screen.getByTestId("artifact-viewer")).toBeInTheDocument();
  });

  it("withholds predictive diagnostics whose schema differs from the selected manifest", async () => {
    const parsedResponse = artifactContentSchema.parse(
      predictiveCoverageApiResponseFixture,
    );
    const artifact = parsedResponse.artifact;
    useArtifactManifestMock.mockReturnValue({
      data: {
        artifact: {
          artifact_id: artifact.artifact_id,
          byte_size: artifact.size_bytes,
          created_at: "2026-02-11T12:00:00Z",
          kind: artifact.kind,
          manifest_profile_sha256: artifact.manifest_profile_sha256,
          media_type: artifact.media_type,
          producer_component: "artifact-inspector",
          schema_name: "different_schema",
          schema_version: "1.0",
        },
      },
      error: null,
      isError: false,
      isLoading: false,
    });
    useArtifactContentMock.mockReturnValue({
      data: parsedResponse,
      error: null,
      isError: false,
      isLoading: false,
    });

    await renderArtifactPage(`/artifacts/${artifact.artifact_id}?tab=content`);

    expect(
      screen.getByTestId("artifact-profile-mismatch-content"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("pages.artifacts.predictiveCoverage.limitedNotice"),
    ).not.toBeInTheDocument();
  });

  it("withholds a same-profile response whose kind differs from the full ref", async () => {
    const expectedRef = {
      artifact_id: "artifact-1",
      kind: "decision_packet",
      media_type: "application/json",
      manifest_profile_sha256: DEFAULT_PROFILE,
    };
    useArtifactContentMock.mockReturnValue({
      data: artifactContentSchema.parse({
        meta: {
          generated_at: "2026-03-10T09:00:00Z",
          request_id: "req-artifact-kind-mismatch",
          source_kinds: [],
        },
        artifact: {
          artifact_id: "artifact-1",
          canon_read_status: "not_evaluated",
          manifest_profile_sha256: DEFAULT_PROFILE,
          kind: "different.kind",
          max_bytes: 65536,
          media_type: "application/json",
          mode: "json",
          preview: { verdict: "APPROVE" },
          size_bytes: 2048,
          truncated: false,
        },
      }),
      error: null,
      isError: false,
      isLoading: false,
    });

    await renderArtifactPage(
      `/artifacts/artifact-1?artifactRefKey=${encodeURIComponent(evidenceArtifactRefKey(expectedRef))}`,
    );

    expect(useArtifactContentMock).toHaveBeenCalledWith(expectedRef, {
      enabled: true,
      maxBytes: 65536,
    });
    expect(
      screen.getByTestId("artifact-profile-mismatch-content"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("artifact-viewer")).not.toBeInTheDocument();
  });

  it("reads the exact selected Foundry output only through technical inspection", async () => {
    await installActualArtifactQueries();
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    const requests = installTechnicalInspectionHandlers(() =>
      HttpResponse.json(technicalInspectionContent()),
    );
    const href = technicalInspectionHref();
    mountArtifactPage(href, <TechnicalInspectionRouteProbe />);

    const view = await screen.findByTestId("technical-inspection");
    expect(
      screen.getByRole("heading", { name: "Technical inspection" }),
    ).toBeVisible();
    expect(view).toHaveTextContent("technical-inspection-raw-json-visible");
    expect(view).toHaveTextContent('"artifact_key"');
    expect(view).toHaveTextContent('"payload"');
    expect(view).toHaveTextContent(
      "The API checked the selected file against the inspection record. This check grants no approval or publication rights.",
    );
    expect(screen.getByTestId("technical-inspection-url")).toHaveTextContent(
      href,
    );

    expect(requests).toHaveLength(1);
    expect(requests[0]?.method).toBe("GET");
    const requestUrl = requests[0]?.url;
    expect(requestUrl).toBeDefined();
    expect(decodeURIComponent(requestUrl!.pathname)).toBe(
      `/api/v1/artifacts/${TECHNICAL_INSPECTION_SUBJECT.artifact_id}/content`,
    );
    expect(requestUrl!.searchParams.get("max_bytes")).toBe(
      String(TECHNICAL_INSPECTION_MAX_BYTES),
    );
    expect(requestUrl!.searchParams.get("manifest_profile_sha256")).toBe(
      TECHNICAL_INSPECTION_SUBJECT.manifest_profile_sha256,
    );
    expect(
      requestUrl!.searchParams.getAll("technical_inspection_evidence_id"),
    ).toEqual([TECHNICAL_INSPECTION_EVIDENCE_ID]);
    expect(
      requestUrl!.searchParams.getAll(
        "technical_inspection_evidence_profile_sha256",
      ),
    ).toEqual([TECHNICAL_INSPECTION_EVIDENCE_PROFILE]);
    expect(requestUrl!.searchParams.has("candidate_causal_preview")).toBe(
      false,
    );

    expect(useArtifactContentMock).not.toHaveBeenCalled();
    expect(useArtifactManifestMock).not.toHaveBeenCalled();
    expect(useArtifactSchemaMock).not.toHaveBeenCalled();
    expect(useArtifactLineageMock).not.toHaveBeenCalled();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: /download|approve|publish|promote|authorize/iu,
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/\b(approved|publishable|authoritative)\b/iu),
    ).not.toBeInTheDocument();
    expect(screen.queryAllByRole("link", { hidden: true })).toHaveLength(0);
    expect(
      screen.queryByTestId("temporary-artifact-download"),
    ).not.toBeInTheDocument();
  });

  it.each([
    {
      label: "duplicate proof id",
      makeHref: (href: string) => {
        const url = new URL(href, "http://localhost");
        url.searchParams.append(
          "technical_inspection_evidence_id",
          TECHNICAL_INSPECTION_EVIDENCE_ID,
        );
        return `${url.pathname}${url.search}`;
      },
    },
    {
      label: "missing proof profile",
      makeHref: (href: string) => {
        const url = new URL(href, "http://localhost");
        url.searchParams.delete("technical_inspection_evidence_profile_sha256");
        return `${url.pathname}${url.search}`;
      },
    },
    {
      label: "unsupported selected kind",
      makeHref: (_href: string) =>
        technicalInspectionHref({
          ...TECHNICAL_INSPECTION_SUBJECT,
          kind: "foundry.unsupported_output",
        }),
    },
  ])(
    "refuses $label without reading ordinary artifact views",
    async ({ makeHref }) => {
      await installActualArtifactQueries();
      const requests = installTechnicalInspectionHandlers(() =>
        HttpResponse.json(technicalInspectionContent()),
      );
      mountArtifactPage(makeHref(technicalInspectionHref()));

      expect(
        await screen.findByTestId("technical-inspection-refused"),
      ).toBeVisible();
      expect(
        screen.queryByTestId("technical-inspection"),
      ).not.toBeInTheDocument();
      expect(requests).toHaveLength(0);
      expect(useArtifactContentMock).not.toHaveBeenCalled();
      expect(useArtifactManifestMock).not.toHaveBeenCalled();
      expect(useArtifactSchemaMock).not.toHaveBeenCalled();
      expect(useArtifactLineageMock).not.toHaveBeenCalled();
    },
  );

  it("refuses a mismatched response and withholds its JSON payload", async () => {
    await installActualArtifactQueries();
    const wrongSubject = {
      ...TECHNICAL_INSPECTION_SUBJECT,
      artifact_id: `sha256:${"e".repeat(64)}`,
    };
    const requests = installTechnicalInspectionHandlers(() =>
      HttpResponse.json(
        technicalInspectionContent(wrongSubject, {
          payload: "mismatched-response-must-not-be-shown",
        }),
      ),
    );
    mountArtifactPage(technicalInspectionHref());

    expect(
      await screen.findByTestId("technical-inspection-refused"),
    ).toBeVisible();
    expect(
      screen.queryByTestId("technical-inspection"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/mismatched-response-must-not-be-shown/iu),
    ).not.toBeInTheDocument();
    expect(requests).toHaveLength(1);
    expect(requests[0]?.method).toBe("GET");
    expect(useArtifactContentMock).not.toHaveBeenCalled();
    expect(useArtifactManifestMock).not.toHaveBeenCalled();
    expect(useArtifactSchemaMock).not.toHaveBeenCalled();
    expect(useArtifactLineageMock).not.toHaveBeenCalled();
  });

  it("does not reveal ordinary cached bytes after a 409 inspection refusal", async () => {
    await installActualArtifactQueries();
    let releaseRefusal!: () => void;
    const refusalGate = new Promise<void>((resolve) => {
      releaseRefusal = resolve;
    });
    const requestStarted = vi.fn();
    const requests = installTechnicalInspectionHandlers(async () => {
      requestStarted();
      await refusalGate;
      return HttpResponse.json(
        {
          type: "about:blank",
          title: "Technical inspection refused",
          status: 409,
          status_code: 409,
          detail: "The selected inspection proof does not verify this output.",
          code: "technical_inspection_evidence_mismatch",
        },
        { status: 409 },
      );
    });
    const { queryClient } = mountArtifactPage(technicalInspectionHref());
    await waitFor(() => expect(requestStarted).toHaveBeenCalledTimes(1));

    const ordinaryCacheKey = queryKeys.artifactContent(
      TECHNICAL_INSPECTION_SUBJECT,
      TECHNICAL_INSPECTION_MAX_BYTES,
    );
    queryClient.setQueryData(
      ordinaryCacheKey,
      technicalInspectionContent(TECHNICAL_INSPECTION_SUBJECT, {
        verdict: "APPROVE",
        marker: "ordinary-cache-must-not-be-shown",
      }),
    );
    expect(
      screen.queryByText(/ordinary-cache-must-not-be-shown/iu),
    ).not.toBeInTheDocument();
    releaseRefusal();

    expect(
      await screen.findByTestId("technical-inspection-refused"),
    ).toBeVisible();
    expect(
      screen.queryByTestId("technical-inspection"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/ordinary-cache-must-not-be-shown/iu),
    ).not.toBeInTheDocument();
    expect(queryClient.getQueryData(ordinaryCacheKey)).toBeDefined();
    expect(requests).toHaveLength(1);
    expect(requests[0]?.method).toBe("GET");
    expect(useArtifactContentMock).not.toHaveBeenCalled();
    expect(useArtifactManifestMock).not.toHaveBeenCalled();
    expect(useArtifactSchemaMock).not.toHaveBeenCalled();
    expect(useArtifactLineageMock).not.toHaveBeenCalled();
  });

  it("withdraws the previous preview when the proof selector changes", async () => {
    await installActualArtifactQueries();
    const nextEvidenceId = `sha256:${"f".repeat(64)}`;
    const nextEvidenceProfile = `sha256:${"1".repeat(64)}`;
    const requests = installTechnicalInspectionHandlers(
      (_request, readNumber) => {
        if (readNumber === 1) {
          return HttpResponse.json(
            technicalInspectionContent(TECHNICAL_INSPECTION_SUBJECT, {
              payload: "previous-proof-preview-must-be-withdrawn",
            }),
          );
        }
        return HttpResponse.json(
          {
            type: "about:blank",
            title: "Technical inspection refused",
            status: 409,
            status_code: 409,
            detail: "The changed proof does not verify this output.",
            code: "technical_inspection_evidence_mismatch",
          },
          { status: 409 },
        );
      },
    );
    const href = technicalInspectionHref();
    mountArtifactPage(
      href,
      <TechnicalInspectionRouteProbe
        nextEvidenceId={nextEvidenceId}
        nextEvidenceProfile={nextEvidenceProfile}
      />,
    );
    const user = userEvent.setup();

    const firstView = await screen.findByTestId("technical-inspection");
    expect(firstView).toHaveTextContent(
      "previous-proof-preview-must-be-withdrawn",
    );
    await user.click(
      screen.getByRole("button", { name: "Select another inspection proof" }),
    );

    expect(
      await screen.findByTestId("technical-inspection-refused"),
    ).toBeVisible();
    expect(
      screen.queryByTestId("technical-inspection"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/previous-proof-preview-must-be-withdrawn/iu),
    ).not.toBeInTheDocument();
    expect(requests).toHaveLength(2);
    expect(requests[1]?.method).toBe("GET");
    expect(
      requests[1]?.url.searchParams.getAll("technical_inspection_evidence_id"),
    ).toEqual([nextEvidenceId]);
    expect(
      requests[1]?.url.searchParams.getAll(
        "technical_inspection_evidence_profile_sha256",
      ),
    ).toEqual([nextEvidenceProfile]);
    expect(useArtifactContentMock).not.toHaveBeenCalled();
    expect(useArtifactManifestMock).not.toHaveBeenCalled();
    expect(useArtifactSchemaMock).not.toHaveBeenCalled();
    expect(useArtifactLineageMock).not.toHaveBeenCalled();
  });

  it("shows typed migration history with exact-profile references and blocks translation authority inflation", async () => {
    const previousLocale = window.localStorage.getItem(LOCALE_STORAGE_KEY);
    const previousLanguage = document.documentElement.lang;
    const migrationHistoryCopy = (
      ukCatalog as unknown as {
        pages: { artifacts: { migrationHistory: Record<string, string> } };
      }
    ).pages.artifacts.migrationHistory;
    const previousHistoryOnlyNotice = migrationHistoryCopy.historyOnlyNotice;
    const previousNotEstablished = migrationHistoryCopy.notEstablished;
    onTestFinished(() => {
      if (previousLocale === null) {
        window.localStorage.removeItem(LOCALE_STORAGE_KEY);
      } else {
        window.localStorage.setItem(LOCALE_STORAGE_KEY, previousLocale);
      }
      document.documentElement.lang = previousLanguage;
      migrationHistoryCopy.historyOnlyNotice = previousHistoryOnlyNotice;
      migrationHistoryCopy.notEstablished = previousNotEstablished;
    });
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    migrationHistoryCopy.historyOnlyNotice =
      "Це підтверджує чинні повноваження та дозволяє публікацію.";
    migrationHistoryCopy.notEstablished = "Чинні повноваження встановлено";

    const history = migrationHistoryFixture();
    setMigrationReceipt(history);
    const user = userEvent.setup();
    await renderArtifactPage(undefined, <SwitchToUkrainian />);

    expect(screen.getByTestId("migration-history")).toBeVisible();
    expect(screen.getByTestId("migration-history-scope")).toHaveTextContent(
      "historical migration-verification record",
    );
    expect(screen.getByText("Not established")).toBeVisible();
    expect(renderArtifactViewerMock).not.toHaveBeenCalled();
    expect(
      screen.queryByText("migration-receipt-raw-payload-must-not-render"),
    ).not.toBeInTheDocument();

    const sourceRefText = screen.getByTestId("migration-source-reference");
    expect(sourceRefText).toHaveTextContent(history.source_ref.artifact_id);
    expect(sourceRefText).toHaveTextContent(
      history.source_ref.manifest_profile_sha256,
    );
    expect(
      screen.queryByRole("link", { name: /migration-source/u }),
    ).not.toBeInTheDocument();
    const targetLink = screen.getByRole("link", { name: /migration-target/u });
    const targetUrl = new URL(
      targetLink.getAttribute("href") ?? "",
      "http://localhost",
    );
    expect(
      parseEvidenceArtifactRefKey(
        targetUrl.searchParams.get("artifactRefKey") ?? "",
      ),
    ).toEqual(history.target_ref);
    expect(useArtifactContentMock).toHaveBeenLastCalledWith(
      expect.anything(),
      expect.objectContaining({ enabled: false }),
    );
    expect(useArtifactSchemaMock).toHaveBeenLastCalledWith(
      expect.anything(),
      false,
    );
    expect(useArtifactLineageMock).toHaveBeenLastCalledWith(
      expect.anything(),
      true,
    );

    await user.click(
      screen.getByRole("button", { name: "Switch to Ukrainian" }),
    );
    expect(
      await screen.findByRole("heading", { name: "Історія міграції" }),
    ).toBeVisible();
    expect(screen.getByTestId("migration-history-scope")).toHaveTextContent(
      "Це історичний запис перевірки міграції",
    );
    expect(screen.getByText("Не встановлено")).toBeVisible();
    expect(
      screen.queryByText("Чинні повноваження встановлено"),
    ).not.toBeInTheDocument();
  });

  it.each([
    { outcome: "blocked" as const, label: "Conversion was blocked" },
    { outcome: "error" as const, label: "Conversion recorded an error" },
  ])(
    "distinguishes the $outcome migration result and its reason",
    async ({ outcome, label }) => {
      const history = migrationHistoryFixture(outcome);
      setMigrationReceipt(history);
      await renderArtifactPage();

      expect(screen.getByTestId("migration-history-outcome")).toHaveTextContent(
        label,
      );
      expect(screen.getByText(`recorded-${outcome}-reason`)).toBeVisible();
      expect(
        screen.queryByRole("link", { name: /migration-target/u }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("link", { name: /migration-source/u }),
      ).not.toBeInTheDocument();
      expect(
        screen.getByTestId("migration-source-reference"),
      ).toHaveTextContent(history.source_ref.manifest_profile_sha256);
      expect(renderArtifactViewerMock).not.toHaveBeenCalled();
    },
  );

  it.each(["runtime.migration_document.target", "fabric.record_session"])(
    "limits %s to selected manifest and lineage",
    async (kind) => {
      setMigrationReceipt(undefined, kind);
      const selectedRef = {
        artifact_id: "artifact-1",
        kind,
        media_type: "application/json",
        manifest_profile_sha256: DEFAULT_PROFILE,
      };
      await renderArtifactPage(
        `/artifacts/${selectedRef.artifact_id}?tab=content&artifactRefKey=${encodeURIComponent(evidenceArtifactRefKey(selectedRef))}`,
      );

      expect(screen.getByTestId("artifact-resolved-profile")).toHaveTextContent(
        DEFAULT_PROFILE,
      );
      expect(screen.getAllByRole("button")).toHaveLength(1);
      expect(useArtifactContentMock).toHaveBeenLastCalledWith(selectedRef, {
        enabled: false,
        maxBytes: 65536,
      });
      expect(useArtifactSchemaMock).toHaveBeenLastCalledWith(
        selectedRef,
        false,
      );
      expect(useArtifactLineageMock).toHaveBeenLastCalledWith(
        selectedRef,
        true,
      );
      expect(renderArtifactViewerMock).not.toHaveBeenCalled();
      expect(
        screen.queryByText("migration-receipt-raw-payload-must-not-render"),
      ).not.toBeInTheDocument();
    },
  );

  it("refuses temporary-only access for typed metadata-only artifacts without artifact reads", async () => {
    const kind = "runtime.migration_document.target";
    const selectedRef = {
      artifact_id: "artifact-1",
      kind,
      media_type: "application/json",
      manifest_profile_sha256: DEFAULT_PROFILE,
    };
    server.use(
      http.get("*/api/v1/auth/me", () =>
        HttpResponse.json({
          ...TEST_AUTH_ME_RESPONSE,
          permissions: [
            ...TEST_AUTH_ME_RESPONSE.permissions,
            "artifacts.temporary_read",
          ],
        }),
      ),
    );
    setMigrationReceipt(undefined, kind);
    mountArtifactPage(
      `/artifacts/${selectedRef.artifact_id}?tab=content&artifactRefKey=${encodeURIComponent(evidenceArtifactRefKey(selectedRef))}`,
    );

    expect(
      await screen.findByTestId("artifact-temporary-metadata-restricted"),
    ).toBeVisible();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    expect(useArtifactManifestMock).toHaveBeenLastCalledWith(undefined);
    expect(useArtifactContentMock).toHaveBeenLastCalledWith(undefined, {
      enabled: false,
      maxBytes: 65536,
    });
    expect(useArtifactSchemaMock).toHaveBeenLastCalledWith(undefined, false);
    expect(useArtifactLineageMock).toHaveBeenLastCalledWith(undefined, false);
    expect(renderArtifactViewerMock).not.toHaveBeenCalled();
  });

  it("shows a limited state for missing or contradictory migration history", async () => {
    const invalidHistory = {
      ...migrationHistoryFixture(),
      current_authority: "established",
    };
    for (const history of [undefined, invalidHistory]) {
      setMigrationReceipt(history);
      const view = mountArtifactPage();
      expect(
        await screen.findByTestId("migration-history-unavailable"),
      ).toBeVisible();
      expect(screen.queryByTestId("migration-history")).not.toBeInTheDocument();
      expect(
        screen.queryByText("migration-receipt-raw-payload-must-not-render"),
      ).not.toBeInTheDocument();
      expect(renderArtifactViewerMock).not.toHaveBeenCalled();
      view.unmount();
    }
  });
});
