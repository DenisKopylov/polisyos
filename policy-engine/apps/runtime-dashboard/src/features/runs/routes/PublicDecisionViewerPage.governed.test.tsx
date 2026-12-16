import { createHash, webcrypto } from "node:crypto";

import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";

import { publicDecisionViewerRoute } from "@/features/runs/routes.public";
import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import * as dataExport from "@/shared/ui/dataExport";

import captured from "./__fixtures__/local-data-only.json";

const recordId = `gpr_${"a".repeat(32)}`;
const notEstablished = {
  public_history_establishment: "not_established",
  durable_verifiability: "not_established",
  current_authority: "not_established",
  status_snapshot_selection: "not_established",
  public_evidence_obtainability: "not_established",
};

function governedRecord(version: "v1" | "v2" = "v1") {
  const documentSchemaVersion =
    version === "v1"
      ? "polisyos.governed_public_document.v1"
      : "polisyos.governed_public_document.v2";
  const publicationProfile =
    version === "v1" ? "exact_owner_ledger_v1" : "exact_owner_ledger_v2";
  const publicRecordSchemaVersion =
    version === "v1"
      ? "polisyos.governed_public_record.v1"
      : "polisyos.governed_public_record.v2";
  const publicationRuleVersion =
    version === "v1"
      ? "governed-public-record.v1"
      : "governed-public-record.v2";
  const publicDocumentDigest = `sha256:${"a".repeat(64)}`;
  const decisionId = `gph_${"d".repeat(32)}`;
  const runId = `gph_${"r".repeat(32)}`;
  const claimId = `gph_${"c".repeat(32)}`;
  const selectedBlobHandle = `gph_${"b".repeat(32)}`;
  const selectedViews = [
    {
      artifact_id: selectedBlobHandle,
      manifest_profile_sha256: `gph_${"p".repeat(32)}`,
    },
    {
      artifact_id: selectedBlobHandle,
      manifest_profile_sha256: `gph_${"q".repeat(32)}`,
    },
  ];
  return {
    record_id: recordId,
    publication_class: "governed_public_record",
    report_authentication: "verified",
    cryptographic_signature: "valid",
    report_key_status: "trusted",
    reason_codes: [] as string[],
    decision_id: decisionId,
    issuer_id: "appointed-publication-issuer",
    issued_at: "2026-09-12T12:00:00Z",
    public_document_digest: publicDocumentDigest,
    public_document: {
      schema_version: documentSchemaVersion,
      profile: publicationProfile,
      ledger: {
        schema_version: "2.0",
        run_id: runId,
        base_ledger_ref: null,
        current_claims: [
          {
            schema_version: "1.0",
            claim_id: claimId,
            run_id: runId,
            claim_type: "factual",
            text: "The retained observation applies only within the declared interval.",
            support_status: "supported",
            publishability: "publishable",
            readiness_level: "research_artifact",
            facet_refs: [],
            obligation_refs: [],
            concept_spine_refs: [],
            authority_profile_refs: [],
            baseline_refs: [],
            alternative_refs: [],
            comparison_refs: [],
            method_need_preconditions: [],
            evidence_refs: version === "v2" ? selectedViews : [],
            counterevidence_refs: [],
            ...(version === "v1" && {
              claim_family: null,
              claim_use: null,
              normalized_subject: null,
              decomposition_source_class: null,
              uncertainty_profile_ref: null,
              provenance_ref: null,
            }),
            source_attribution: [],
            reviewer_refs: [],
            blocked_reasons: [],
            metadata: {},
          },
        ],
        events: [
          {
            schema_version: "1.0",
            event_id: `gph_${"e".repeat(32)}`,
            claim_id: claimId,
            run_id: runId,
            action: "created",
            occurred_at: "2026-09-11T12:00:00Z",
            actor_id: `gph_${"o".repeat(32)}`,
            reason: "Claim entered the owner ledger.",
            previous_claim_ref: null,
            next_claim_ref: null,
            evidence_refs: [],
            reviewer_refs: [],
            metadata: {
              claim_type: "factual",
              support_status: "supported",
              publishability: "publishable",
              readiness_level: "research_artifact",
            },
          },
        ],
        retention_policy: { max_events: 20 },
        metadata: { base_schema_version: "1.0", created_by_node_id: null },
      },
      permitted_uses: ["bounded_public_custody"],
      denied_uses: [
        "policy_performance",
        "current_policy_authority",
        "complete_public_history",
        "first_publication",
      ],
      limitations: [
        "Exact assertions and statuses from the initial immutable owner-admitted root snapshot; transition heads are unsupported by this publication profile.",
        "No independent policy-performance claim.",
        "Publication time dates this issuance; historical or live snapshot selection and pending-event cutoff are not established.",
        "gph_ opaque reference handles preserve relations and JSON types; they are not CAS addresses or evidence retrieval URLs.",
        "Public evidence obtainability is not established.",
        "No claim of complete public history, first publication, current authority or indefinite durability.",
        "Disclosure proof covers this exact source tree and public proof metadata, not external side channels.",
      ],
    },
    promoted_record: {
      schema_version: publicRecordSchemaVersion,
      record_id: recordId,
      decision_id: decisionId,
      issuer_id: "appointed-publication-issuer",
      signing_key_id: `sha256:${"b".repeat(64)}`,
      purpose: "governed_public_record",
      rule_version: publicationRuleVersion,
      issued_at: "2026-09-12T12:00:00Z",
      public_document_digest: publicDocumentDigest,
      publication_class: "governed_public_record",
    },
    dimensions: {
      issuer_issuance: "established",
      projection_faithfulness: "established",
      ...notEstablished,
    },
  };
}

function unavailableRecord() {
  return {
    ...governedRecord(),
    report_authentication: "not_established",
    cryptographic_signature: "not_established",
    report_key_status: "not_established",
    reason_codes: ["record_not_issued"],
    decision_id: null,
    issuer_id: null,
    issued_at: null,
    public_document_digest: null,
    public_document: null,
    promoted_record: null,
    dimensions: {
      ...notEstablished,
      issuer_issuance: "not_established",
      projection_faithfulness: "not_established",
    },
  };
}

function jsonResponse(body: unknown) {
  return new Response(JSON.stringify(body), {
    headers: { "Content-Type": "application/json" },
  });
}

function localDataOnlyRecord() {
  const record = governedRecord("v2");
  return {
    ...record,
    public_document: {
      ...record.public_document,
      local_data_only: {
        schema_version: "polisyos.local_data_only_publication_view.v1",
        scope: "isolated_local_test",
        audience: "public",
        authority: { status: "empty", authoritative_for: [] as string[] },
        classification_rule: "fg-39.local-data-only.v1",
        valid_until: "2026-09-13T12:00:00Z",
        omitted_fields: [
          "unselected_claims",
          "source_identifiers",
          "protected_fields",
          "policy_authority",
        ],
        source: {
          status: "observed",
          coordinates: {
            district: "north",
            group: "resident",
            channel: "counter",
          },
          completed_cases: 180,
          population_cases: 250,
          registered_cases: 220,
          observed_through: "2026-09-11",
        },
      },
    },
  };
}

type LocalDataOnlyRecord = ReturnType<typeof localDataOnlyRecord>;

function renderPublicRoute(id = recordId) {
  const router = createMemoryRouter([publicDecisionViewerRoute], {
    initialEntries: [`/public/decisions/${id}`],
  });
  render(
    <LocaleProvider>
      <RouterProvider router={router} />
    </LocaleProvider>,
  );
  return router;
}

const fetchVerification = vi.fn<typeof fetch>();

beforeEach(() => {
  fetchVerification.mockReset();
  vi.stubGlobal("fetch", fetchVerification);
});

afterEach(() => vi.unstubAllGlobals());

describe("governed public record viewer", () => {
  // Recorded by test_local_data_only_publication_native_lifecycle at issuance.
  // This replays the historical API response, including its empty policy authority.
  it.each([
    ["en", "Not established"],
    ["uk", "Не встановлено"],
  ])("keeps the recorded authority boundary in %s", async (locale, label) => {
    const previous = localStorage.getItem(LOCALE_STORAGE_KEY);
    try {
      localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      fetchVerification.mockResolvedValueOnce(jsonResponse(captured));
      renderPublicRoute(captured.record_id);
      expect(await screen.findByTestId("local-data-only-source")).toBeVisible();
      expect(
        screen.getByTestId("verification-dimension-current_authority"),
      ).toHaveTextContent(label);
      expect(fetchVerification).toHaveBeenCalledWith(
        expect.stringContaining("record_id=" + captured.record_id),
        expect.anything(),
      );
    } finally {
      if (previous === null) localStorage.removeItem(LOCALE_STORAGE_KEY);
      else localStorage.setItem(LOCALE_STORAGE_KEY, previous);
    }
  });

  it("withholds the recorded document if only its authority purpose changes", async () => {
    const changed = structuredClone(captured);
    const purposes: string[] =
      changed.public_document.local_data_only.authority.authoritative_for;
    purposes.push("deployment");
    fetchVerification.mockResolvedValueOnce(jsonResponse(changed));
    renderPublicRoute(captured.record_id);
    expect(
      await screen.findByTestId("public-decision-unavailable"),
    ).toBeVisible();
    expect(
      screen.queryByTestId("local-data-only-source"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("governed-public-document"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /download/i }),
    ).not.toBeInTheDocument();
  });

  it("rechecks a selected review window without changing the historical issuance", async () => {
    const record = governedRecord("v2");
    const observation = {
      rule_version: "published-signature-window.v1",
      review_due_at: "2026-09-13T12:00:00Z",
      observed_at: "2026-09-12T12:15:00Z",
      status: "within_signed_window",
      observation_coverage: "complete_for_selected_cut",
      custody_disposition: "monitored",
    };
    fetchVerification
      .mockResolvedValueOnce(
        jsonResponse({ ...record, signature_window: observation }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          ...record,
          signature_window: {
            ...observation,
            observed_at: "2026-09-13T12:15:00Z",
            status: "review_due",
            observation_coverage: "gap",
            custody_disposition: "review_required",
          },
        }),
      );
    renderPublicRoute();

    expect(
      await screen.findByText("Within the signed review window."),
    ).toHaveAttribute("role", "status");
    expect(screen.getByText(observation.review_due_at)).toHaveAttribute(
      "datetime",
      observation.review_due_at,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Refresh verification" }),
    );

    expect(await screen.findByText("Signature review is due.")).toHaveAttribute(
      "role",
      "status",
    );
    expect(
      screen.getByText("A required observation is missing"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("verification-dimension-current_authority"),
    ).toHaveTextContent("Not established");
    expect(screen.getByText(record.public_document_digest)).toBeInTheDocument();
    expect(
      JSON.parse(
        screen.getByTestId("governed-public-document").textContent ?? "",
      ),
    ).toEqual(record.public_document);
    expect(fetchVerification).toHaveBeenCalledTimes(2);
  });

  it.each(["trusted", "revoked"])(
    "preserves the v1 document and independent dimensions with a %s signing key",
    async (reportKeyStatus) => {
      const record = {
        ...governedRecord("v1"),
        report_key_status: reportKeyStatus,
      };
      fetchVerification.mockResolvedValue(jsonResponse(record));
      renderPublicRoute();

      expect(
        await screen.findByRole("heading", { name: "Governed public record" }),
      ).toBeInTheDocument();
      const document = screen.getByTestId("governed-public-document");
      // Compare the whole consumed tree, including nested owner event statuses.
      expect(JSON.parse(document.textContent ?? "")).toEqual(
        record.public_document,
      );
      expect(document).toHaveTextContent('"publishability": "publishable"');
      expect(document).toHaveTextContent('"action": "created"');
      expect(screen.getByTestId("governed-record-issuer")).toHaveTextContent(
        record.issuer_id,
      );
      expect(
        within(screen.getByTestId("governed-record-issued-at")).getByText(
          record.issued_at,
        ),
      ).toHaveAttribute("datetime", record.issued_at);
      const timeSemantics = screen.getByTestId(
        "public-decision-time-semantics",
      );
      expect(
        within(timeSemantics).getByTestId("time-semantics-as-of"),
      ).toHaveTextContent("Time not established");
      expect(
        within(timeSemantics).getByTestId("time-semantics-as-of"),
      ).toHaveAttribute("data-raw-value", "epoch_projection_not_established");
      expect(
        within(timeSemantics).getByTestId("time-semantics-epoch"),
      ).toHaveTextContent("Epoch not established");
      expect(
        within(timeSemantics).getByTestId("time-semantics-epoch-status"),
      ).toHaveTextContent("not established");
      expect(
        within(timeSemantics).getByTestId("time-semantics-validity"),
      ).toHaveTextContent("not established");
      expect(
        within(timeSemantics).getByTestId("time-semantics-revalidation"),
      ).toHaveTextContent("not established");
      expect(timeSemantics).not.toHaveTextContent(record.issued_at);
      expect(
        screen.getByTestId("governed-record-key-status"),
      ).toHaveTextContent(
        reportKeyStatus === "trusted" ? "Trusted" : "Revoked",
      );
      for (const dimension of ["issuer_issuance", "projection_faithfulness"]) {
        expect(
          screen.getByTestId(`verification-dimension-${dimension}`),
        ).toHaveTextContent("Established");
        expect(
          screen.getByTestId(`verification-dimension-${dimension}`),
        ).not.toHaveTextContent("Not established");
      }
      for (const dimension of Object.keys(notEstablished)) {
        expect(
          screen.getByTestId(`verification-dimension-${dimension}`),
        ).toHaveTextContent("Not established");
      }
      expect(screen.getByText("Bounded public custody")).toBeInTheDocument();
      expect(screen.getByText("Current policy authority")).toBeInTheDocument();
      const machine = screen.getByRole("link", {
        name: "Machine-readable verification",
      });
      const machineUrl = new URL(machine.getAttribute("href") ?? "");
      expect(machineUrl.pathname).toBe("/api/v1/public-decisions/verification");
      expect(machineUrl.searchParams.get("record_id")).toBe(record.record_id);
      expect(machineUrl.searchParams.has("representation")).toBe(false);
      expect(
        Boolean(
          screen.queryByRole("button", {
            name: "Download the verified public document",
          }),
        ),
      ).toBe(reportKeyStatus === "trusted");
      expect(
        screen.queryByText("Decision verified", { exact: true }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("public-verification-record"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("publication-packet-panel"),
      ).not.toBeInTheDocument();
      expect(screen.queryByText(/historical issuance/i) !== null).toBe(
        reportKeyStatus === "revoked",
      );
    },
  );

  it.each([
    { kind: "governed", buildRecord: () => governedRecord("v2") },
    { kind: "local data-only", buildRecord: localDataOnlyRecord },
    { kind: "captured local data-only", buildRecord: () => captured },
  ])(
    "negotiates the exact $kind attachment and withholds changed bytes",
    async ({ buildRecord }) => {
      const record = buildRecord();
      const bytes = new TextEncoder().encode(
        JSON.stringify(record.public_document),
      );
      const digest = `sha256:${createHash("sha256").update(bytes).digest("hex")}`;
      const served =
        record === captured
          ? captured
          : {
              ...record,
              public_document_digest: digest,
              promoted_record: {
                ...record.promoted_record,
                public_document_digest: digest,
              },
            };
      expect(served.public_document_digest).toBe(digest);
      expect(served.promoted_record.public_document_digest).toBe(digest);
      const mediaType = "application/vnd.polisyos.public-decision+json";
      const headers = { "Content-Type": mediaType };
      const saveFile = vi
        .spyOn(dataExport, "exportCapturedResponseBytes")
        .mockImplementation(() => undefined);
      vi.stubGlobal("crypto", webcrypto);
      try {
        fetchVerification
          .mockResolvedValueOnce(jsonResponse(served))
          .mockResolvedValueOnce(new Response(bytes, { headers }))
          .mockResolvedValueOnce(new Response("changed document", { headers }));
        renderPublicRoute(record.record_id);
        const button = await screen.findByRole("button", {
          name: "Download the verified public document",
        });
        fireEvent.click(button);
        await waitFor(() => expect(saveFile).toHaveBeenCalledTimes(1));
        const [filename, savedBytes, mimeType] = saveFile.mock.calls[0]!;
        expect(filename).toBe("public-decision.json");
        expect(Array.from(savedBytes)).toEqual(Array.from(bytes));
        expect(mimeType).toBe("application/json");
        expect(fetchVerification).toHaveBeenNthCalledWith(
          2,
          expect.stringContaining(`record_id=${record.record_id}`),
          expect.objectContaining({
            cache: "no-store",
            credentials: "omit",
            redirect: "error",
            headers: { Accept: mediaType },
          }),
        );
        await waitFor(() => expect(button).toBeEnabled());
        fireEvent.click(button);
        expect(await screen.findByRole("alert")).toHaveTextContent(
          "The exact public document could not be downloaded.",
        );
        expect(saveFile).toHaveBeenCalledTimes(1);
      } finally {
        saveFile.mockRestore();
      }
    },
  );

  it("renders the v2 governed record and preserves its complete public document", async () => {
    const record = governedRecord("v2");
    fetchVerification.mockResolvedValue(jsonResponse(record));
    renderPublicRoute();

    expect(
      await screen.findByRole("heading", { name: "Governed public record" }),
    ).toBeInTheDocument();
    const renderedDocument = JSON.parse(
      screen.getByTestId("governed-public-document").textContent ?? "",
    );
    expect(renderedDocument).toEqual(record.public_document);
    const evidenceRefs =
      renderedDocument.ledger.current_claims[0].evidence_refs;
    expect(evidenceRefs).toHaveLength(2);
    expect(evidenceRefs[0].artifact_id).toBe(evidenceRefs[1].artifact_id);
    expect(evidenceRefs[0].manifest_profile_sha256).not.toBe(
      evidenceRefs[1].manifest_profile_sha256,
    );
    expect(evidenceRefs).toEqual([
      {
        artifact_id: `gph_${"b".repeat(32)}`,
        manifest_profile_sha256: `gph_${"p".repeat(32)}`,
      },
      {
        artifact_id: `gph_${"b".repeat(32)}`,
        manifest_profile_sha256: `gph_${"q".repeat(32)}`,
      },
    ]);
    expect(record.public_document.schema_version).toBe(
      "polisyos.governed_public_document.v2",
    );
    expect(record.public_document.profile).toBe("exact_owner_ledger_v2");
    expect(record.promoted_record.schema_version).toBe(
      "polisyos.governed_public_record.v2",
    );
    expect(record.promoted_record.rule_version).toBe(
      "governed-public-record.v2",
    );
  });

  it.each([
    ["north", "resident", "counter"],
    ["south", "visitor", "online"],
  ])(
    "reads disclosure for %s/%s/%s with equal counts",
    async (district, group, channel) => {
      const record = localDataOnlyRecord();
      record.public_document.local_data_only.source.coordinates = {
        district,
        group,
        channel,
      };
      fetchVerification.mockResolvedValueOnce(jsonResponse(record));
      renderPublicRoute();
      expect(
        await screen.findByRole("heading", {
          name: "Local data-only public record",
        }),
      ).toBeVisible();
      const scope = screen.getByRole("region", { name: "Disclosure scope" });
      expect(
        within(scope).getByText("Authority for policy decisions"),
      ).toBeVisible();
      expect(within(scope).getByText("Empty")).toBeVisible();
      expect(within(scope).getByText("fg-39.local-data-only.v1")).toBeVisible();
      expect(within(scope).getByText("Source identifiers")).toBeVisible();
      expect(within(scope).getByText("Protected fields")).toBeVisible();
      expect(within(scope).getByText("2026-09-13T12:00:00Z")).toHaveAttribute(
        "datetime",
        record.public_document.local_data_only.valid_until,
      );
      expect(
        screen.getByRole("link", { name: "Inspect the source counts" }),
      ).toHaveAttribute("href", "#local-data-only-source");
      const source = within(screen.getByTestId("local-data-only-source"));
      expect(
        source.getAllByRole("term").map((node) => node.textContent),
      ).toEqual([
        "District",
        "Group",
        "Channel",
        "Observed through",
        "Cases in scope",
        "Registered cases",
        "Completed cases",
      ]);
      expect(
        source.getAllByRole("definition").map((node) => node.textContent),
      ).toEqual([district, group, channel, "2026-09-11", "250", "220", "180"]);
      expect(
        screen.getByText("/api/v1/public-decisions/counterexamples"),
      ).toBeVisible();
      expect(fetchVerification).toHaveBeenCalledTimes(1);
      const documentText =
        screen.getByTestId("governed-public-document").textContent ?? "";
      expect(JSON.parse(documentText)).toEqual(record.public_document);
      expect(
        screen.getByTestId("verification-dimension-current_authority"),
      ).toHaveTextContent("Not established");
    },
  );

  it.each([
    [
      "nonempty authority",
      (record) => {
        record.public_document.local_data_only.authority.authoritative_for.push(
          "deployment",
        );
      },
    ],
    [
      "protected source data",
      (record) => {
        Object.assign(
          record.public_document.local_data_only.source.coordinates,
          {
            protected_source_id: "private-source-canary",
          },
        );
      },
    ],
    [
      "missing source coordinates",
      (record) => {
        Reflect.deleteProperty(
          record.public_document.local_data_only.source,
          "coordinates",
        );
      },
    ],
    [
      "impossible counts",
      (record) => {
        record.public_document.local_data_only.source.completed_cases = 221;
      },
    ],
    [
      "invalid validity period",
      (record) => {
        record.public_document.local_data_only.valid_until =
          "2026-09-12T11:59:59Z";
      },
    ],
    [
      "revoked signing key",
      (record) => {
        record.report_key_status = "revoked";
      },
    ],
    [
      "an extra claim",
      (record) => {
        const claims = record.public_document.ledger.current_claims;
        claims.push({ ...claims[0]!, claim_id: `gph_${"t".repeat(32)}` });
      },
    ],
  ] satisfies [string, (record: LocalDataOnlyRecord) => void][])(
    "withholds a local record carrying %s",
    async (_defect, alter) => {
      const record = localDataOnlyRecord();
      alter(record);
      fetchVerification.mockResolvedValueOnce(jsonResponse(record));
      renderPublicRoute();
      expect(
        await screen.findByTestId("public-decision-unavailable"),
      ).toBeVisible();
      expect(
        screen.queryByTestId("governed-public-document"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("local-data-only-source"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByText(/private-source-canary/),
      ).not.toBeInTheDocument();
    },
  );

  it("withdraws the local source, counterexample path and download after verification is refused", async () => {
    fetchVerification
      .mockResolvedValueOnce(jsonResponse(localDataOnlyRecord()))
      .mockResolvedValueOnce(jsonResponse(unavailableRecord()));
    renderPublicRoute();
    expect(await screen.findByTestId("local-data-only-source")).toBeVisible();
    fireEvent.click(
      screen.getByRole("button", { name: "Refresh verification" }),
    );
    expect(
      await screen.findByTestId("public-decision-unavailable"),
    ).toBeVisible();
    expect(
      screen.queryByTestId("local-data-only-source"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("/api/v1/public-decisions/counterexamples"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: "Download the verified public document",
      }),
    ).not.toBeInTheDocument();
  });

  it("renders every current claim's exact text and independent source states", async () => {
    const record = governedRecord();
    const ledger = record.public_document.ledger;
    const secondClaim = {
      ...ledger.current_claims[0]!,
      claim_id: `gph_${"s".repeat(32)}`,
      text: "The second retained assertion has a separate declared use.",
      readiness_level: "external_briefing",
    };
    ledger.current_claims.push(secondClaim);
    ledger.events.push({
      ...ledger.events[0]!,
      claim_id: secondClaim.claim_id,
      event_id: `gph_${"f".repeat(32)}`,
      metadata: {
        ...ledger.events[0]!.metadata,
        readiness_level: secondClaim.readiness_level,
      },
    });
    fetchVerification.mockResolvedValue(jsonResponse(record));
    renderPublicRoute();

    const claims = await screen.findByTestId("governed-public-claims");
    expect(within(claims).getAllByRole("article")).toHaveLength(
      ledger.current_claims.length,
    );
    for (const claim of ledger.current_claims) {
      const rendered = within(
        screen.getByTestId(`governed-public-claim-${claim.claim_id}`),
      );
      expect(
        rendered.getByText(claim.text, { exact: true }),
      ).toBeInTheDocument();
      expect(
        rendered.getByText(claim.support_status, { exact: true }),
      ).toBeInTheDocument();
      expect(
        rendered.getByText(claim.publishability, { exact: true }),
      ).toBeInTheDocument();
      expect(
        rendered.getByText(claim.readiness_level, { exact: true }),
      ).toBeInTheDocument();
    }
    expect(
      JSON.parse(
        screen.getByTestId("governed-public-document").textContent ?? "",
      ),
    ).toEqual(record.public_document);
  });

  const malformedRecords: [
    string,
    (record: ReturnType<typeof governedRecord>) => unknown,
  ][] = [
    ...(
      ["text", "support_status", "publishability", "readiness_level"] as const
    ).map(
      (
        field,
      ): [string, (record: ReturnType<typeof governedRecord>) => unknown] => [
        `malformed claim ${field}`,
        (r) => ({
          ...r,
          public_document: {
            ...r.public_document,
            ledger: {
              ...r.public_document.ledger,
              current_claims: r.public_document.ledger.current_claims.map(
                (claim) => ({
                  ...claim,
                  [field]: null,
                }),
              ),
            },
          },
        }),
      ],
    ),
    [
      "candidate publication class",
      (r) => ({ ...r, publication_class: "candidate" }),
    ],
    [
      "missing governed discriminator",
      (r) => ({ ...r, publication_class: undefined }),
    ],
    [
      "report-only document",
      (r) => ({ ...r, public_document: { title: "Candidate preview" } }),
    ],
    [
      "candidate profile",
      (r) => ({
        ...r,
        public_document: { ...r.public_document, profile: "candidate_preview" },
      }),
    ],
    [
      "different document schema",
      (r) => ({
        ...r,
        public_document: { ...r.public_document, schema_version: "1.0" },
      }),
    ],
    [
      "mismatched document schema and profile",
      (r) => ({
        ...r,
        public_document: {
          ...r.public_document,
          schema_version: "polisyos.governed_public_document.v2",
        },
      }),
    ],
    [
      "mismatched record schema and rule",
      (r) => ({
        ...r,
        promoted_record: {
          ...r.promoted_record,
          schema_version: "polisyos.governed_public_record.v2",
        },
      }),
    ],
    [
      "cross-version document and record",
      (r) => ({
        ...r,
        public_document: {
          ...r.public_document,
          schema_version: "polisyos.governed_public_document.v2",
          profile: "exact_owner_ledger_v2",
        },
      }),
    ],
    [
      "removed denied use",
      (r) => ({
        ...r,
        public_document: { ...r.public_document, denied_uses: [] },
      }),
    ],
    [
      "invented permitted use",
      (r) => ({
        ...r,
        public_document: {
          ...r.public_document,
          permitted_uses: ["policy_performance"],
        },
      }),
    ],
    [
      "missing limitations",
      (r) => ({
        ...r,
        public_document: { ...r.public_document, limitations: undefined },
      }),
    ],
    [
      "missing current claims",
      (r) => ({
        ...r,
        public_document: {
          ...r.public_document,
          ledger: { ...r.public_document.ledger, current_claims: [] },
        },
      }),
    ],
    [
      "malformed lifecycle",
      (r) => ({
        ...r,
        public_document: {
          ...r.public_document,
          ledger: { ...r.public_document.ledger, events: "withdrawn" },
        },
      }),
    ],
    [
      "candidate signing purpose",
      (r) => ({
        ...r,
        promoted_record: {
          ...r.promoted_record,
          purpose: "public_decision_verification_report",
        },
      }),
    ],
    [
      "different signing rule",
      (r) => ({
        ...r,
        promoted_record: { ...r.promoted_record, rule_version: "candidate.v1" },
      }),
    ],
    ["absent promoted record", (r) => ({ ...r, promoted_record: null })],
    [
      "invalid signature",
      (r) => ({ ...r, cryptographic_signature: "invalid" }),
    ],
    [
      "untrusted signing key",
      (r) => ({ ...r, report_key_status: "untrusted" }),
    ],
    [
      "unverified content",
      (r) => ({ ...r, report_authentication: "not_established" }),
    ],
    [
      "unestablished projection",
      (r) => ({
        ...r,
        dimensions: {
          ...r.dimensions,
          projection_faithfulness: "not_established",
        },
      }),
    ],
    [
      "invented current authority",
      (r) => ({
        ...r,
        dimensions: { ...r.dimensions, current_authority: "established" },
      }),
    ],
    ["extra authority marker", (r) => ({ ...r, decision_verified: true })],
    [
      "private ref on public record",
      (r) => ({
        ...r,
        promoted_record: {
          ...r.promoted_record,
          mandate_ref: { digest: `sha256:${"e".repeat(64)}` },
        },
      }),
    ],
    ...(
      [
        "record_id",
        "decision_id",
        "issuer_id",
        "issued_at",
        "public_document_digest",
      ] as const
    ).map(
      (
        field,
      ): [string, (record: ReturnType<typeof governedRecord>) => unknown] => [
        `unbound ${field}`,
        (r) => ({
          ...r,
          promoted_record: {
            ...r.promoted_record,
            [field]:
              field === "issued_at"
                ? "2026-09-11T12:00:00Z"
                : field === "public_document_digest"
                  ? `sha256:${"c".repeat(64)}`
                  : `gpr_${"z".repeat(32)}`,
          },
        }),
      ],
    ),
  ];

  it.each(malformedRecords)(
    "withholds the document for %s",
    async (_, substitute) => {
      fetchVerification.mockResolvedValue(
        jsonResponse(substitute(governedRecord())),
      );
      renderPublicRoute();
      expect(
        await screen.findByTestId("public-decision-unavailable"),
      ).toBeInTheDocument();
      expect(
        screen.queryByTestId("governed-public-document"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("public-decision-time-semantics"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByText(/The retained observation applies/),
      ).not.toBeInTheDocument();
    },
  );

  it("does not interpret a report-only response as a governed record", async () => {
    const { publication_class: _, ...response } = unavailableRecord();
    fetchVerification.mockResolvedValue(jsonResponse(response));
    renderPublicRoute();
    expect(
      await screen.findByText(/verification_request_failed/),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("governed-public-document"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("public-decision-time-semantics"),
    ).not.toBeInTheDocument();
  });

  it("withholds absent records and does not render freeform authority reasons", async () => {
    fetchVerification.mockResolvedValue(
      jsonResponse({
        ...unavailableRecord(),
        reason_codes: ["Decision verified"],
      }),
    );
    renderPublicRoute();
    expect(
      await screen.findByTestId("public-decision-unavailable"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Decision verified/)).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("governed-public-document"),
    ).not.toBeInTheDocument();
  });

  it.each([`gpr_${"a".repeat(31)}`, `gpr_${"a".repeat(33)}`, "gpr_candidate"])(
    "refuses a positive response for malformed public identifier %s",
    async (id) => {
      const record = governedRecord();
      fetchVerification.mockResolvedValue(
        jsonResponse({
          ...record,
          record_id: id,
          promoted_record: { ...record.promoted_record, record_id: id },
        }),
      );
      renderPublicRoute(id);
      expect(
        await screen.findByTestId("public-decision-unavailable"),
      ).toBeInTheDocument();
      expect(
        screen.queryByTestId("governed-public-document"),
      ).not.toBeInTheDocument();
    },
  );

  it("removes a governed record on navigation and ignores its late readback", async () => {
    let finishRead!: (response: Response) => void;
    fetchVerification.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishRead = resolve;
        }),
    );
    const nextId = `gpr_${"n".repeat(32)}`;
    fetchVerification.mockResolvedValueOnce(
      jsonResponse({ ...unavailableRecord(), record_id: nextId }),
    );
    const router = renderPublicRoute();
    await waitFor(() => expect(fetchVerification).toHaveBeenCalledTimes(1));
    const signal = fetchVerification.mock.calls[0]?.[1]?.signal;
    await act(() => router.navigate(`/public/decisions/${nextId}`));
    expect(signal?.aborted).toBe(true);
    expect(
      await screen.findByTestId("public-decision-unavailable"),
    ).toBeInTheDocument();
    await act(async () => finishRead(jsonResponse(governedRecord())));
    expect(
      screen.queryByTestId("governed-public-document"),
    ).not.toBeInTheDocument();
  });
});
