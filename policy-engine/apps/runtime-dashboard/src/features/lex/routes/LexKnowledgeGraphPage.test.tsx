import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";

import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";

const {
  useCapabilitiesMock,
  useLexGraphStatsMock,
  useLexPipelineStatusMock,
  useLexSearchProfileMock,
  refetchLexSearchProfileMock,
  useLexSearchMock,
  useLexTriggerMock,
  useTelemetryReadyMarkMock,
} = vi.hoisted(() => ({
  useCapabilitiesMock: vi.fn(),
  useLexGraphStatsMock: vi.fn(),
  useLexPipelineStatusMock: vi.fn(),
  useLexSearchProfileMock: vi.fn(),
  refetchLexSearchProfileMock: vi.fn(),
  useLexSearchMock: vi.fn(),
  useLexTriggerMock: vi.fn(),
  useTelemetryReadyMarkMock: vi.fn(),
}));

vi.mock("@/api/hooks/useCapabilities", () => ({
  useCapabilities: (...args: unknown[]) => useCapabilitiesMock(...args),
}));

vi.mock("@/api/hooks/useLexGraphStats", () => ({
  useLexGraphStats: (...args: unknown[]) => useLexGraphStatsMock(...args),
}));

vi.mock("@/api/hooks/useLexPipelineStatus", () => ({
  useLexPipelineStatus: (...args: unknown[]) =>
    useLexPipelineStatusMock(...args),
}));

vi.mock("@/api/hooks/useLexSearch", () => ({
  useLexSearch: (...args: unknown[]) => useLexSearchMock(...args),
}));

vi.mock("@/api/hooks/useLexSearchProfile", () => ({
  useLexSearchProfile: (...args: unknown[]) => useLexSearchProfileMock(...args),
}));

vi.mock("@/api/hooks/useLexTrigger", () => ({
  useLexTrigger: (...args: unknown[]) => useLexTriggerMock(...args),
}));

vi.mock("@/app/providers/TelemetryProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/app/providers/TelemetryProvider")
  >("@/app/providers/TelemetryProvider");
  return {
    ...actual,
    useTelemetryReadyMark: (...args: unknown[]) =>
      useTelemetryReadyMarkMock(...args),
  };
});

vi.mock("@/shared/i18n/LocaleProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/shared/i18n/LocaleProvider")
  >("@/shared/i18n/LocaleProvider");
  return {
    ...actual,
    useI18n: () => {
      const localized = actual.useOptionalI18n();
      return {
        t: (key: string, payload?: Record<string, unknown>) => {
          if (key.startsWith("pages.lex.stageLabels.")) {
            return localized.t(key);
          }
          return payload ? `${key}:${JSON.stringify(payload)}` : key;
        },
      };
    },
  };
});

import LexKnowledgeGraphPage from "@/features/lex/routes/LexKnowledgeGraphPage";
import { createQueryHookWrapper } from "@/test/queryHook";

function readBlobText(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () =>
      reject(reader.error ?? new Error("Failed to read export blob"));
    reader.onload = () => resolve(String(reader.result));
    reader.readAsText(blob);
  });
}

function renderLexPage(query = "") {
  const search = new URLSearchParams({ q: query }).toString();
  return render(
    <MemoryRouter initialEntries={[`/?${search}`]}>
      <LexKnowledgeGraphPage />
    </MemoryRouter>,
    { wrapper: createQueryHookWrapper() },
  );
}

describe("LexKnowledgeGraphPage", () => {
  beforeEach(() => {
    useCapabilitiesMock.mockReset();
    useCapabilitiesMock.mockReturnValue({
      data: {
        features: [{ key: "lex_pipeline", label: "Lex pipeline" }],
      },
    });
    useLexGraphStatsMock.mockReset();
    useLexGraphStatsMock.mockReturnValue({
      data: {
        db_exists: true,
        top_entity_types: [{ count: 3, entity_type: "statute" }],
        top_predicates: [{ count: 5, predicate: "cites" }],
        total_entities: 14,
        total_facts: 22,
        total_provisions: 7,
      },
      error: null,
      isFetching: false,
      refetch: vi.fn(),
    });
    useLexPipelineStatusMock.mockReset();
    useLexPipelineStatusMock.mockImplementation(
      (pipelineId: string | null) => ({
        data: pipelineId
          ? {
              error_message: null,
              progress_summary: { parse: 12 },
              state: "running",
            }
          : undefined,
      }),
    );
    useLexSearchMock.mockReset();
    useLexSearchProfileMock.mockReset();
    useLexSearchProfileMock.mockImplementation((outputDir: string) => ({
      data: {
        output_dir: outputDir,
        query_generation_intent: [
          {
            basis_kind: "legal_lex_facts_embedding",
            generation_id: "generation-facts-1",
            inventory_json:
              '{"basis":{"basis_kind":"legal_lex_facts_embedding"}}',
          },
        ],
        status: "available",
      },
      error: null,
      refetch: refetchLexSearchProfileMock,
    }));
    refetchLexSearchProfileMock.mockReset();
    refetchLexSearchProfileMock.mockResolvedValue({
      data: {
        output_dir: "data/lex_knowledge",
        query_generation_intent: [
          {
            basis_kind: "legal_lex_facts_embedding",
            generation_id: "generation-facts-1",
            inventory_json:
              '{"basis":{"basis_kind":"legal_lex_facts_embedding"}}',
          },
        ],
        status: "available",
      },
      error: null,
    });
    useLexSearchMock.mockReturnValue({
      data: {
        query: "transportability",
        results: [
          {
            confidence: 0.91,
            doc_name: "Directive",
            fact_id: "fact-1",
            fact_text: "Transport rules apply.",
            norm_type: "obligation",
            object_name: "citizens",
            predicate: "applies_to",
            provision_citation: "Art. 1",
            subject_name: "policy",
          },
        ],
        search_mode: "vector",
        search_status: "executed",
        total: 1,
        vector_refusal_code: null,
      },
      error: null,
      isPending: false,
      mutate: vi.fn(),
      variables: {
        output_dir: "data/lex_knowledge",
        query: "transportability",
      },
    });
    useLexTriggerMock.mockReset();
    useLexTriggerMock.mockReturnValue({
      data: undefined,
      error: null,
      isPending: false,
      mutate: vi.fn(
        (
          payload: Record<string, unknown>,
          options?: {
            onSuccess?: (data: {
              message: string;
              pipeline_id: string;
              status: string;
            }) => void;
          },
        ) => {
          options?.onSuccess?.({
            message: "accepted",
            pipeline_id: "pipe-1",
            status: "accepted",
          });
        },
      ),
    });
    useTelemetryReadyMarkMock.mockReset();
  });

  it("renders graph metrics, search results, and pipeline status after launch", async () => {
    const user = userEvent.setup();
    renderLexPage("transportability");

    expect(screen.getByTestId("lex-page")).toBeInTheDocument();
    expect(screen.getByText("pages.lex.heroTitle")).toBeInTheDocument();
    expect(screen.getByText("cites")).toBeInTheDocument();
    expect(screen.getByText("statute: 3")).toBeInTheDocument();
    expect(screen.getByText("Transport rules apply.")).toBeInTheDocument();

    await user.click(screen.getByTestId("lex-stage-parse"));
    await user.click(screen.getByTestId("lex-resume-toggle"));

    await user.click(
      screen.getByRole("button", { name: "pages.lex.launchPipeline" }),
    );

    expect(
      useLexTriggerMock.mock.results[0]?.value.mutate,
    ).toHaveBeenCalledWith(
      expect.objectContaining({
        cards_path: "data/data_lex/edrnpa_cards_2026-04-05.xml",
        output_dir: "data/lex_knowledge",
        resume: true,
        stages: expect.objectContaining({
          parse: false,
        }),
      }),
      expect.any(Object),
    );
    expect(screen.getByText("pipe-1")).toBeInTheDocument();
    expect(screen.getByText("running")).toBeInTheDocument();
    expect(useTelemetryReadyMarkMock).toHaveBeenCalledWith(
      "lex.knowledge.page",
      { routeId: "lex.knowledge" },
    );
  });

  it.each([
    {
      locale: "en",
      names: [
        "Document parsing",
        "Document structuring",
        "Claim extraction",
        "Graph construction",
        "Embedding generation",
      ],
    },
    {
      locale: "uk",
      names: [
        "Розбір документів",
        "Структурування документів",
        "Виділення тверджень",
        "Побудова графа",
        "Створення векторних представлень",
      ],
    },
  ])(
    "uses the same $locale stage names for launch and progress",
    async ({ locale, names }) => {
      const previousLocale = localStorage.getItem(LOCALE_STORAGE_KEY);
      localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      try {
        const user = userEvent.setup();
        useLexPipelineStatusMock.mockImplementation(
          (pipelineId: string | null) => ({
            data: pipelineId
              ? {
                  state: "running",
                  progress_summary: {
                    parse: 31,
                    structured: 32,
                    spo_extracted: 33,
                    graph: 34,
                    embed: 35,
                    verify_signatures: 36,
                  },
                }
              : undefined,
          }),
        );
        renderLexPage();

        for (const name of names) {
          expect(screen.getByRole("button", { name })).toHaveAttribute(
            "aria-pressed",
            "true",
          );
        }
        await user.click(screen.getByTestId("lex-stage-structure"));
        await user.click(screen.getByTestId("lex-stage-spo"));
        await user.click(
          screen.getByRole("button", { name: "pages.lex.launchPipeline" }),
        );

        expect(
          useLexTriggerMock.mock.results[0]?.value.mutate,
        ).toHaveBeenCalledWith(
          expect.objectContaining({
            stages: {
              parse: true,
              structure: false,
              spo: false,
              graph: true,
              embed: true,
            },
          }),
          expect.any(Object),
        );
        for (const name of names) {
          expect(screen.getByText(`${name}:`)).toBeVisible();
        }
        expect(screen.getByText("verify_signatures:")).toBeVisible();
        expect(screen.getByText("36")).toBeVisible();
      } finally {
        if (previousLocale === null) {
          localStorage.removeItem(LOCALE_STORAGE_KEY);
        } else {
          localStorage.setItem(LOCALE_STORAGE_KEY, previousLocale);
        }
      }
    },
  );

  it("keeps transport failures distinct from completed empty search", () => {
    useLexGraphStatsMock.mockReturnValueOnce({
      data: {
        db_exists: false,
        top_entity_types: [],
        top_predicates: [],
        total_entities: 0,
        total_facts: 0,
        total_provisions: 0,
      },
      error: new Error("stats failed"),
      isFetching: false,
      refetch: vi.fn(),
    });
    useLexSearchMock.mockReturnValue({
      error: new Error("search failed"),
      isPending: false,
      mutate: vi.fn(),
      variables: { output_dir: "data/lex_knowledge", query: "missing" },
    });

    renderLexPage("missing");

    expect(
      screen.getByText(
        'pages.lex.noKnowledgeGraph:{"outputDir":"data/lex_knowledge"}',
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/stats failed/)).toBeInTheDocument();
    expect(screen.getByText(/search failed/)).toBeInTheDocument();
    expect(
      screen.queryByText('pages.lex.noResults:{"query":"missing"}'),
    ).not.toBeInTheDocument();
  });

  it("labels extracted source claims and qualifies extraction confidence", () => {
    const quotedClaim = 'Source wording: "may" remains unchanged.';
    useLexSearchMock.mockReturnValue({
      data: {
        query: "annual leave",
        results: [
          {
            confidence: 0.91,
            doc_name: "Directive",
            fact_id: "fact-quoted",
            fact_text: quotedClaim,
            norm_type: "obligation",
            object_name: "employees",
            predicate: "may take",
            provision_citation: "Article 17",
            subject_name: "employee",
          },
        ],
        search_mode: "vector",
        search_status: "executed",
        total: 1,
        vector_refusal_code: null,
        legal_relation_refusal: null,
      },
      error: null,
      isPending: false,
      mutate: vi.fn(),
      variables: { output_dir: "data/lex_knowledge", query: "annual leave" },
    });

    renderLexPage("annual leave");

    expect(
      screen.getByRole("button", {
        name: "pages.lex.downloadExtractedClaimsTableCsv",
      }),
    ).toBeEnabled();
    expect(
      screen.getByRole("button", {
        name: "pages.lex.downloadLegalSearchSourceDetailsJson",
      }),
    ).toBeEnabled();
    expect(
      screen.getByText("pages.lex.columns.extractedClaim"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.lex.columns.extractionConfidence"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("lex-extraction-confidence-note"),
    ).toHaveAttribute("role", "note");
    expect(
      screen.getByText("pages.lex.extractionConfidenceNotice"),
    ).toBeInTheDocument();
    expect(screen.getByText(quotedClaim)).toBeInTheDocument();
    expect(screen.getByText("0.91")).toBeInTheDocument();
  });

  it("shows legal relation verification refusal separately from an empty search", () => {
    useLexSearchMock.mockReturnValue({
      data: {
        query: "annual leave",
        results: [],
        search_mode: "vector",
        search_status: "executed",
        total: 0,
        vector_refusal_code: null,
        legal_relation_refusal: {
          code: "legal_source_relation_verification_not_established",
          status: "verification_missing",
        },
      },
      error: null,
      isPending: false,
      mutate: vi.fn(),
      variables: { output_dir: "data/lex_knowledge", query: "annual leave" },
    });

    renderLexPage("annual leave");

    const refusal = screen.getByTestId("lex-search-legal-relation-refusal");
    expect(refusal).toHaveAttribute("role", "alert");
    expect(refusal).toHaveTextContent(
      "pages.lex.legalRelationVerificationMissing",
    );
    expect(refusal).toHaveTextContent("verification_missing");
    expect(refusal).toHaveTextContent(
      "legal_source_relation_verification_not_established",
    );
    expect(screen.getByTestId("lex-search-result-mode")).toHaveTextContent(
      "pages.lex.hybridSearchMode",
    );
    expect(
      screen.getByText('pages.lex.noResults:{"query":"annual leave"}'),
    ).toBeInTheDocument();
  });

  it("keeps the typed Legal refusal and response metadata in JSON exports", async () => {
    const user = userEvent.setup();
    const refusal = {
      code: "legal_source_relation_verification_not_established",
      status: "verification_missing",
    } as const;
    useLexSearchMock.mockReturnValue({
      data: {
        meta: {
          generated_at: "2026-10-16T00:00:00Z",
          request_id: "request-legal-search",
          source_kinds: ["core_run"],
        },
        query: "annual leave",
        results: [
          {
            confidence: 0.91,
            doc_name: "Directive",
            fact_id: "candidate-annual-leave",
            fact_text: "Candidate text about annual leave.",
            norm_type: "obligation",
            object_name: "employees",
            predicate: "may take",
            provision_citation: "Article 17",
            subject_name: "employee",
          },
        ],
        search_mode: "vector",
        search_status: "executed",
        total: 1,
        vector_refusal_code: null,
        legal_relation_refusal: refusal,
      },
      error: null,
      isPending: false,
      mutate: vi.fn(),
      variables: { output_dir: "data/lex_knowledge", query: "annual leave" },
    });
    const createObjectUrl = vi
      .spyOn(URL, "createObjectURL")
      .mockReturnValue("blob:legal-search-export");
    const revokeObjectUrl = vi
      .spyOn(URL, "revokeObjectURL")
      .mockImplementation(() => undefined);
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => undefined);

    try {
      renderLexPage("annual leave");
      expect(
        screen.queryByRole("button", {
          name: "pages.lex.downloadExtractedClaimsTableCsv",
        }),
      ).not.toBeInTheDocument();
      expect(screen.getByTestId("lex-csv-export-refusal")).toHaveTextContent(
        "pages.lex.csvRefusalNotice",
      );
      expect(
        screen.getByRole("button", {
          name: "pages.lex.downloadLegalSearchSourceDetailsJson",
        }),
      ).toBeEnabled();

      await user.click(
        screen.getByRole("button", {
          name: "pages.lex.downloadLegalSearchSourceDetailsJson",
        }),
      );

      expect(click).toHaveBeenCalledTimes(1);
      const blob = createObjectUrl.mock.calls[0]?.[0];
      expect(blob).toBeInstanceOf(Blob);
      if (!(blob instanceof Blob)) {
        throw new Error("JSON export did not create a Blob");
      }
      const exported = JSON.parse(await readBlobText(blob));
      expect(exported).toMatchObject({
        meta: {
          generated_at: "2026-10-16T00:00:00Z",
          request_id: "request-legal-search",
        },
        outputDir: "data/lex_knowledge",
        query: "annual leave",
        search_mode: "vector",
        search_status: "executed",
        total: 1,
        vector_refusal_code: null,
        legal_relation_refusal: refusal,
      });
      expect(exported.results).toHaveLength(1);
      expect(revokeObjectUrl).toHaveBeenCalledWith("blob:legal-search-export");
    } finally {
      createObjectUrl.mockRestore();
      revokeObjectUrl.mockRestore();
      click.mockRestore();
    }
  });

  it("posts the click-framed selected profile and displays returned retrieval mode", async () => {
    const user = userEvent.setup();
    const mutate = vi.fn();
    refetchLexSearchProfileMock.mockResolvedValueOnce({
      data: {
        output_dir: "data/lex_knowledge",
        query_generation_intent: [
          {
            basis_kind: "legal_lex_facts_embedding",
            generation_id: "generation-facts-click-time",
            inventory_json:
              '{"basis":{"basis_kind":"legal_lex_facts_embedding"}}',
          },
        ],
        status: "available",
      },
      error: null,
    });
    useLexSearchMock.mockReturnValue({
      data: {
        query: "transportability",
        results: [],
        search_mode: "vector",
        search_status: "executed",
        total: 0,
        vector_refusal_code: null,
      },
      error: null,
      isPending: false,
      mutate,
      variables: {
        output_dir: "data/lex_knowledge",
        query: "transportability",
      },
    });
    renderLexPage();

    await user.type(
      screen.getByLabelText("pages.lex.knowledgeSearch"),
      "transportability",
    );
    await user.click(screen.getByRole("button", { name: "pages.lex.search" }));

    await waitFor(() => {
      expect(refetchLexSearchProfileMock).toHaveBeenCalled();
      expect(mutate).toHaveBeenCalledWith({
        query: "transportability",
        top_k: 20,
        output_dir: "data/lex_knowledge",
        query_generation_intent: [
          {
            basis_kind: "legal_lex_facts_embedding",
            generation_id: "generation-facts-click-time",
            inventory_json:
              '{"basis":{"basis_kind":"legal_lex_facts_embedding"}}',
          },
        ],
      });
    });
    expect(screen.getByTestId("lex-search-result-mode")).toHaveTextContent(
      "pages.lex.hybridSearchMode",
    );
  });

  it("keeps a typed no-profile refusal visible with text results", async () => {
    const user = userEvent.setup();
    const mutate = vi.fn();
    useLexSearchProfileMock.mockReturnValue({
      data: {
        output_dir: "data/lex_knowledge",
        refusal_code: "selected_generation_unavailable",
        status: "refused",
      },
      error: null,
      refetch: refetchLexSearchProfileMock,
    });
    refetchLexSearchProfileMock.mockResolvedValue({
      data: {
        output_dir: "data/lex_knowledge",
        refusal_code: "selected_generation_unavailable",
        status: "refused",
      },
      error: null,
    });
    useLexSearchMock.mockReturnValue({
      data: {
        query: "missing generation",
        results: [],
        search_mode: "text",
        search_status: "executed",
        total: 0,
        vector_refusal_code: "query_profile_unavailable",
      },
      error: null,
      isPending: false,
      mutate,
      variables: {
        output_dir: "data/lex_knowledge",
        query: "missing generation",
      },
    });
    renderLexPage();

    await user.type(
      screen.getByLabelText("pages.lex.knowledgeSearch"),
      "missing generation",
    );
    await user.click(screen.getByRole("button", { name: "pages.lex.search" }));

    await waitFor(() => {
      expect(mutate).toHaveBeenCalledWith({
        query: "missing generation",
        top_k: 20,
        output_dir: "data/lex_knowledge",
      });
    });
    expect(screen.getByTestId("lex-search-profile-status")).toHaveTextContent(
      "pages.lex.selectedProfileUnavailable",
    );
    expect(screen.getByTestId("lex-search-profile-status")).toHaveTextContent(
      "selected_generation_unavailable",
    );
    expect(screen.getByTestId("lex-search-result-mode")).toHaveTextContent(
      "pages.lex.textSearchMode pages.lex.vectorSearchRefused query_profile_unavailable",
    );
    expect(
      screen.getByText('pages.lex.noResults:{"query":"missing generation"}'),
    ).toBeVisible();
  });

  it.each([
    [
      "graph_missing",
      'pages.lex.noKnowledgeGraph:{"outputDir":"data/lex_knowledge"}',
    ],
    ["search_failed", "pages.lex.searchExecutionFailed"],
    [
      "relation_verification_missing",
      "pages.lex.searchExecutionRelationUnavailable",
    ],
  ])(
    "displays %s without an executed method or zero-hit claim",
    (status, label) => {
      useLexSearchMock.mockReturnValue({
        data: {
          query: "annual leave",
          results: [],
          search_mode: null,
          search_status: status,
          total: null,
          vector_refusal_code: "query_profile_unavailable",
        },
        error: null,
        isPending: false,
        mutate: vi.fn(),
        variables: { output_dir: "data/lex_knowledge", query: "annual leave" },
      });
      renderLexPage("annual leave");

      expect(
        screen.getByTestId("lex-search-execution-outcome"),
      ).toHaveTextContent(label);
      expect(
        screen.queryByTestId("lex-search-result-mode"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByText('pages.lex.noResults:{"query":"annual leave"}'),
      ).not.toBeInTheDocument();
    },
  );

  it("withholds returned rows and export when a different graph is selected", () => {
    renderLexPage("transportability");
    expect(screen.getByText("Transport rules apply.")).toBeVisible();
    expect(
      screen.getByRole("button", {
        name: "pages.lex.downloadLegalSearchSourceDetailsJson",
      }),
    ).toBeVisible();

    fireEvent.change(screen.getByLabelText("pages.lex.outputDirectory"), {
      target: { value: "data/another-lex-graph" },
    });

    expect(
      screen.queryByText("Transport rules apply."),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("lex-search-result-mode"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: "pages.lex.downloadLegalSearchSourceDetailsJson",
      }),
    ).not.toBeInTheDocument();
  });
});
