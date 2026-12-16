import { z } from "zod";

import { API_BASE_URL } from "@/shared/lib/constants";

const publicDocumentMediaType = "application/vnd.polisyos.public-decision+json";

const notEstablished = z.literal("not_established");
const verificationReason = z.enum([
  "promoted_public_record_not_established",
  "client_token_not_server_issued",
  "record_not_issued",
  "issuance_index_invalid",
  "issuance_index_write_failed",
  "verification_issuer_not_configured",
  "public_document_invalid",
  "record_evidence_unavailable",
  "record_signature_missing",
  "record_signature_invalid",
  "record_key_untrusted",
  "record_key_revoked",
  "record_issuer_purpose_untrusted",
  "record_binding_invalid",
  "public_document_binding_invalid",
]);
const verificationDimensions = z.strictObject({
  issuer_issuance: notEstablished,
  projection_faithfulness: notEstablished,
  public_history_establishment: notEstablished,
  durable_verifiability: notEstablished,
  current_authority: notEstablished,
  status_snapshot_selection: notEstablished,
  public_evidence_obtainability: notEstablished,
});

const verificationResponse = z.strictObject({
  record_id: z.string().min(1),
  report_authentication: z.enum(["verified", "invalid", "not_established"]),
  cryptographic_signature: z.enum(["valid", "invalid", "not_established"]),
  report_key_status: z.enum([
    "trusted",
    "revoked",
    "untrusted",
    "not_established",
  ]),
  reason_codes: z.array(verificationReason),
  decision_id: z.string().min(1).nullable(),
  issuer_id: z.string().min(1).nullable(),
  issued_at: z.iso.datetime({ offset: true }).nullable(),
  public_document_digest: z
    .string()
    .regex(/^sha256:[0-9a-f]{64}$/u)
    .nullable(),
  public_document: z.looseObject({ title: z.string().min(1) }).nullable(),
  promoted_record: z.null(),
  dimensions: verificationDimensions,
});

const publicRecordId = z.string().regex(/^gpr_[A-Za-z0-9_-]{32}$/u);
const publicDigest = z.string().regex(/^sha256:[0-9a-f]{64}$/u);
const jsonObject = z.record(z.string(), z.json());
const claimText = z.string().min(1);
const claimReferences = z.array(z.string());
const artifactReferences = z.array(jsonObject);
// The owner preserves omitted optional fields and explicit nulls in signed documents.
const publicClaim = z.strictObject({
  schema_version: z.literal("1.0"),
  claim_id: claimText,
  run_id: claimText,
  claim_type: claimText,
  claim_family: claimText.nullable().optional(),
  claim_use: claimText.nullable().optional(),
  text: claimText,
  normalized_subject: z.string().nullable().optional(),
  support_status: claimText,
  publishability: claimText,
  readiness_level: claimText,
  facet_refs: claimReferences,
  obligation_refs: claimReferences,
  concept_spine_refs: claimReferences,
  authority_profile_refs: claimReferences,
  baseline_refs: claimReferences,
  alternative_refs: claimReferences,
  comparison_refs: claimReferences,
  method_need_preconditions: z.array(jsonObject),
  decomposition_source_class: claimText.nullable().optional(),
  evidence_refs: artifactReferences,
  counterevidence_refs: artifactReferences,
  uncertainty_profile_ref: jsonObject.nullable().optional(),
  provenance_ref: jsonObject.nullable().optional(),
  source_attribution: claimReferences,
  reviewer_refs: artifactReferences,
  blocked_reasons: z.array(z.string()),
  metadata: jsonObject,
});

// The owner admits claims and relocates private references. Preserve its entire
// JSON tree here; decoding is not a second source-policy or evidence verifier.
const governedPublicDocumentFields = {
  ledger: z.strictObject({
    schema_version: z.literal("2.0"),
    run_id: z.string().min(1),
    base_ledger_ref: jsonObject.nullable(),
    current_claims: z.array(publicClaim).min(1),
    events: z.array(jsonObject),
    retention_policy: jsonObject,
    metadata: jsonObject,
  }),
  permitted_uses: z.tuple([z.literal("bounded_public_custody")]),
  denied_uses: z.tuple([
    z.literal("policy_performance"),
    z.literal("current_policy_authority"),
    z.literal("complete_public_history"),
    z.literal("first_publication"),
  ]),
  limitations: z.array(z.string()),
};
const localDataOnlyPublicationView = z.strictObject({
  schema_version: z.literal("polisyos.local_data_only_publication_view.v1"),
  scope: z.literal("isolated_local_test"),
  audience: z.literal("public"),
  authority: z.strictObject({
    status: z.literal("empty"),
    authoritative_for: z.tuple([]),
  }),
  classification_rule: z.literal("fg-39.local-data-only.v1"),
  valid_until: z.iso.datetime({ offset: true }),
  omitted_fields: z.tuple([
    z.literal("unselected_claims"),
    z.literal("source_identifiers"),
    z.literal("protected_fields"),
    z.literal("policy_authority"),
  ]),
  source: z
    .strictObject({
      status: z.literal("observed"),
      coordinates: z.strictObject({
        district: z.string().min(1),
        group: z.string().min(1),
        channel: z.string().min(1),
      }),
      completed_cases: z.int().nonnegative(),
      population_cases: z.int().positive(),
      registered_cases: z.int().nonnegative(),
      observed_through: z.iso.date(),
    })
    .refine(
      (counts) =>
        counts.completed_cases <= counts.registered_cases &&
        counts.registered_cases <= counts.population_cases,
      "local_data_only_source_counts_invalid",
    ),
});
const governedPublicDocument = z.discriminatedUnion("schema_version", [
  z.strictObject({
    schema_version: z.literal("polisyos.governed_public_document.v1"),
    profile: z.literal("exact_owner_ledger_v1"),
    ...governedPublicDocumentFields,
  }),
  z.strictObject({
    schema_version: z.literal("polisyos.governed_public_document.v2"),
    profile: z.literal("exact_owner_ledger_v2"),
    ...governedPublicDocumentFields,
    local_data_only: localDataOnlyPublicationView.optional(),
  }),
]);
const governedPublicRecordFields = {
  record_id: publicRecordId,
  decision_id: z.string().min(1),
  issuer_id: z.string().min(1),
  signing_key_id: publicDigest,
  purpose: z.literal("governed_public_record"),
  issued_at: z.iso.datetime({ offset: true }),
  public_document_digest: publicDigest,
  publication_class: z.literal("governed_public_record"),
};
const governedPublicRecord = z.discriminatedUnion("schema_version", [
  z.strictObject({
    schema_version: z.literal("polisyos.governed_public_record.v1"),
    rule_version: z.literal("governed-public-record.v1"),
    ...governedPublicRecordFields,
  }),
  z.strictObject({
    schema_version: z.literal("polisyos.governed_public_record.v2"),
    rule_version: z.literal("governed-public-record.v2"),
    ...governedPublicRecordFields,
  }),
]);
const publicRecordSchemaByDocument = {
  "polisyos.governed_public_document.v1": "polisyos.governed_public_record.v1",
  "polisyos.governed_public_document.v2": "polisyos.governed_public_record.v2",
} as const;
const signatureWindow = z.strictObject({
  rule_version: z.literal("published-signature-window.v1"),
  review_due_at: z.iso.datetime({ offset: true }),
  status: z.enum(["within_signed_window", "review_due", "signing_key_revoked"]),
  observation_coverage: z.enum([
    "not_established",
    "complete_for_selected_cut",
    "gap",
  ]),
  observed_at: z.iso.datetime({ offset: true }).nullable(),
  custody_disposition: z.enum([
    "not_established",
    "monitored",
    "review_required",
    "protected_review_recorded",
  ]),
});
const governedVerificationResponse = z
  .discriminatedUnion("report_authentication", [
    z.strictObject({
      publication_class: z.literal("governed_public_record"),
      record_id: publicRecordId,
      report_authentication: z.literal("verified"),
      cryptographic_signature: z.literal("valid"),
      // Revocation does not erase historical issuance or grant current authority.
      report_key_status: z.enum(["trusted", "revoked"]),
      reason_codes: z.array(z.string()).length(0),
      decision_id: z.string().min(1),
      issuer_id: z.string().min(1),
      issued_at: z.iso.datetime({ offset: true }),
      public_document_digest: publicDigest,
      public_document: governedPublicDocument,
      promoted_record: governedPublicRecord,
      signature_window: signatureWindow.nullable().optional(),
      dimensions: verificationDimensions.extend({
        issuer_issuance: z.literal("established"),
        projection_faithfulness: z.literal("established"),
      }),
    }),
    z.strictObject({
      publication_class: z.literal("governed_public_record"),
      record_id: publicRecordId,
      report_authentication: z.enum(["invalid", "not_established"]),
      cryptographic_signature: z.enum(["valid", "invalid", "not_established"]),
      report_key_status: z.enum([
        "trusted",
        "revoked",
        "untrusted",
        "not_established",
      ]),
      reason_codes: z.array(z.string()),
      decision_id: z.null().default(null),
      issuer_id: z.null().default(null),
      issued_at: z.null().default(null),
      public_document_digest: z.null().default(null),
      public_document: z.null().default(null),
      promoted_record: z.null().default(null),
      dimensions: verificationDimensions,
    }),
  ])
  .superRefine((response, context) => {
    if (response.report_authentication !== "verified") return;
    if (
      response.promoted_record.schema_version !==
      publicRecordSchemaByDocument[response.public_document.schema_version]
    ) {
      context.addIssue({
        code: "custom",
        path: ["promoted_record", "schema_version"],
        message: "governed_public_record_projection_version_mismatch",
      });
    }
    for (const field of [
      "record_id",
      "decision_id",
      "issuer_id",
      "issued_at",
      "public_document_digest",
    ] as const) {
      if (response[field] !== response.promoted_record[field]) {
        context.addIssue({
          code: "custom",
          path: ["promoted_record", field],
          message: "governed_public_record_binding_invalid",
        });
      }
    }
    const { public_document: document } = response;
    const localView =
      document.schema_version === "polisyos.governed_public_document.v2"
        ? document.local_data_only
        : undefined;
    if (
      localView &&
      (response.report_key_status !== "trusted" ||
        Date.parse(localView.valid_until) <= Date.parse(response.issued_at) ||
        document.ledger.current_claims.length !== 1 ||
        document.ledger.current_claims[0]?.claim_type !== "factual")
    ) {
      context.addIssue({
        code: "custom",
        path: ["public_document", "local_data_only"],
        message: "local_data_only_publication_scope_invalid",
      });
    }
  });

type VerificationReport = z.infer<typeof verificationResponse>;
export type LocalDataOnlyPublicationView = z.infer<
  typeof localDataOnlyPublicationView
>;
export type GovernedPublicRecordVerification = z.infer<
  typeof governedVerificationResponse
>;
export type AuthenticatedGovernedPublicRecord = Extract<
  GovernedPublicRecordVerification,
  { report_authentication: "verified" }
>;
export type PublicDecisionVerification =
  | VerificationReport
  | GovernedPublicRecordVerification;

export function isGovernedPublicRecordVerification(
  response: PublicDecisionVerification,
): response is GovernedPublicRecordVerification {
  return "publication_class" in response;
}

/** Build the anonymous server route for the selected record. */
export function publicDecisionVerificationUrl(recordId: string): string {
  const url = new URL(
    "/api/v1/public-decisions/verification",
    new URL(API_BASE_URL || "/", window.location.origin),
  );
  url.searchParams.set("record_id", recordId);
  return url.toString();
}

/** Recheck the public attachment and match its bytes to the displayed digest. */
export async function fetchVerifiedPublicDocument(
  recordId: string,
  expectedDigest: string,
  signal: AbortSignal,
): Promise<Uint8Array> {
  const response = await fetch(publicDecisionVerificationUrl(recordId), {
    signal,
    cache: "no-store",
    credentials: "omit",
    redirect: "error",
    headers: { Accept: publicDocumentMediaType },
  });
  if (
    !response.ok ||
    response.headers.get("Content-Type") !== publicDocumentMediaType
  ) {
    throw new TypeError("verified_public_document_not_established");
  }
  const bytes = await response.arrayBuffer();
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  const hex = Array.from(new Uint8Array(digest), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
  if (`sha256:${hex}` !== expectedDigest) {
    throw new TypeError("public_document_binding_invalid");
  }
  return new Uint8Array(bytes);
}

/** Admit only the server's exact response for the requested immutable record. */
export async function fetchPublicDecisionVerification(
  recordId: string,
  signal: AbortSignal,
): Promise<PublicDecisionVerification> {
  const response = await fetch(publicDecisionVerificationUrl(recordId), {
    signal,
    cache: "no-store",
    credentials: "omit",
    redirect: "error",
  });
  if (!response.ok) throw new TypeError("verification_request_failed");
  const payload: unknown = await response.json();
  // The governed namespace cannot fall back to the legacy report-only contract.
  const result = recordId.startsWith("gpr_")
    ? governedVerificationResponse.parse(payload)
    : verificationResponse.parse(payload);
  if (result.record_id !== recordId) {
    throw new TypeError("verification_record_mismatch");
  }
  return result;
}

/** Authentication concerns this report, never the unestablished PUBLIC dimensions. */
export function isAuthenticatedVerificationRecord(
  response: VerificationReport,
): boolean {
  return (
    response.report_authentication === "verified" &&
    response.cryptographic_signature === "valid" &&
    response.report_key_status === "trusted" &&
    response.decision_id !== null &&
    response.issuer_id !== null &&
    response.issued_at !== null &&
    response.public_document_digest !== null &&
    response.public_document !== null
  );
}

/** Unknown server text cannot add an authority claim to a public error. */
export function joinPublicVerificationReasonCodes(
  reasonCodes: VerificationReport["reason_codes"],
): string {
  return reasonCodes.join(", ") || "verification_not_established";
}
