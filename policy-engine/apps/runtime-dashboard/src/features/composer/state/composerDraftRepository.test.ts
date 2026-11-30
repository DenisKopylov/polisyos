import type { WorkflowLaunchFormInputValues } from "@/features/composer/domain/forms";
import {
  buildComposerDraftKey,
  createComposerDraftRepository,
  type ComposerDraftRecord,
} from "@/features/composer/state/composerDraftRepository";

const scope = { tenantId: "tenant-a", userId: "reviewer-a" };
const workflowDraft = {
  fromRunId: "run-7",
  key: "workflow:run-7",
  mode: "workflow",
  updatedAt: 1_710_000_000_000,
  values: {
    checkpointPolicy: "strict",
    customParams: [],
    dataSourceRef: "artifact-1",
    dataSourceProfileSha256: "",
    dataSourceType: "snapshot",
    executionIntent: "Launch a verified run",
    expectedOutputs: [
      { description: "Decision packet", kind: "decision_packet" },
    ],
    governanceConstraints: [
      { rule: "legal review", scope: "legal", severity: "warning" },
    ],
    modelSpecRef: "model-default",
    policySpecRef: "policy-default",
    trinityRef: "trinity-default",
  },
} satisfies ComposerDraftRecord & {
  mode: "workflow";
  values: WorkflowLaunchFormInputValues;
};
const nlDraft: ComposerDraftRecord = {
  fromRunId: null,
  key: "nl:new",
  mode: "nl",
  updatedAt: 1_710_000_000_001,
  values: {
    boundedCandidateExperiment: false,
    checkpointPolicy: "strict",
    domainHint: "custom",
    executionIntent: "Find constraints",
    expectedOutputs: [
      { description: "Decision packet", kind: "decision_packet" },
    ],
    governanceConstraints: [
      { rule: "legal review", scope: "legal", severity: "warning" },
    ],
    maxIterations: 3,
    maxParallelModels: 2,
    nlDataSourceRef: "artifact-2",
    nlDataSourceProfileSha256: "",
    valueDataProfileArtifactId: "",
    valueDataProfileSha256: "",
    valueDataUnitId: "",
    modelSpecArtifactId: "",
    modelSpecProfileSha256: "",
    policySpecArtifactId: "",
    policySpecProfileSha256: "",
    calibrationRuleArtifactId: "",
    calibrationRuleProfileSha256: "",
    nlRequest: "Assess the policy",
    perModelBudgetUsd: "",
    runBudgetUsd: "",
    runBudgetScope: "",
    selectedLlmModels: ["openai/gpt-5.4"],
  },
};
const partialWorkflowDraft: ComposerDraftRecord = {
  ...workflowDraft,
  fromRunId: null,
  key: "workflow:new",
  values: { ...workflowDraft.values, dataSourceRef: "" },
};
const partialNlDraft: ComposerDraftRecord = {
  ...nlDraft,
  values: {
    ...nlDraft.values,
    nlRequest: "",
    selectedLlmModels: [],
  },
};

function createMemoryPort() {
  const records = new Map<string, unknown>();
  return {
    delete: vi.fn(async (key: string) => {
      records.delete(key);
    }),
    get: vi.fn(async (key: string) => records.get(key)),
    put: vi.fn(async (record: { envelope: unknown; key: string }) => {
      records.set(record.key, record);
    }),
    records,
  };
}

function deferred<Value>() {
  let resolve: (value: Value) => void = () => undefined;
  const promise = new Promise<Value>((resolvePromise) => {
    resolve = resolvePromise;
  });
  return { promise, resolve };
}

describe("composerDraftRepository", () => {
  it("builds stable logical keys for new and cloned drafts", () => {
    expect(buildComposerDraftKey("workflow", null)).toBe("workflow:new");
    expect(buildComposerDraftKey("nl", "run-7")).toBe("nl:run-7");
  });

  it("hydrates legacy workflow drafts without inventing a selected profile", async () => {
    const port = createMemoryPort();
    const repository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: port,
    });
    const { dataSourceProfileSha256: _profile, ...legacyValues } =
      workflowDraft.values;
    const legacyDraft = {
      ...workflowDraft,
      values: legacyValues,
    } as unknown as ComposerDraftRecord;

    await expect(repository.save(scope, legacyDraft)).resolves.toBe(true);
    await expect(
      repository.load(scope, workflowDraft.key),
    ).resolves.toMatchObject({
      values: {
        dataSourceProfileSha256: "",
        dataSourceRef: "artifact-1",
      },
    });
  });

  it("rejects unknown workflow draft values without rewriting the saved record", async () => {
    const port = createMemoryPort();
    const repository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: port,
    });
    await expect(repository.save(scope, workflowDraft)).resolves.toBe(true);
    const physicalKey = port.put.mock.calls[0]![0].key as string;
    const valid = port.records.get(physicalKey) as {
      envelope: Record<string, unknown>;
      key: string;
    };
    const encodedPayload = valid.envelope.encodedPayload as Record<
      string,
      unknown
    >;
    const values = encodedPayload.values as Record<string, unknown>;
    const storedWithUnknownValue = {
      ...valid,
      envelope: {
        ...valid.envelope,
        encodedPayload: {
          ...encodedPayload,
          values: {
            ...values,
            unexpectedWorkflowValue: "must not be stripped",
          },
        },
      },
    };
    port.records.set(physicalKey, storedWithUnknownValue);
    const serializedRecordBeforeLoad = JSON.stringify(storedWithUnknownValue);

    await expect(repository.load(scope, workflowDraft.key)).resolves.toBeNull();
    expect(port.records.get(physicalKey)).toBe(storedWithUnknownValue);
    expect(JSON.stringify(port.records.get(physicalKey))).toBe(
      serializedRecordBeforeLoad,
    );
    expect(port.put).toHaveBeenCalledTimes(1);
  });

  it("does not touch IndexedDB without a settled tenant-user scope", async () => {
    const port = createMemoryPort();
    const repository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: port,
    });

    await expect(repository.load(null, workflowDraft.key)).resolves.toBeNull();
    await expect(repository.save(null, workflowDraft)).resolves.toBe(false);
    await expect(repository.delete(null, workflowDraft.key)).resolves.toBe(
      false,
    );

    expect(port.get).not.toHaveBeenCalled();
    expect(port.put).not.toHaveBeenCalled();
    expect(port.delete).not.toHaveBeenCalled();
  });

  it("persists and hydrates valid workflow and natural-language drafts in one scope", async () => {
    const port = createMemoryPort();
    const repository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: port,
      // @ts-expect-error The composer TTL is fixed by its canonical owner.
      ttlMs: 48 * 60 * 60 * 1_000,
    });

    await expect(repository.save(scope, workflowDraft)).resolves.toBe(true);
    await expect(repository.save(scope, nlDraft)).resolves.toBe(true);
    await expect(repository.load(scope, workflowDraft.key)).resolves.toEqual(
      workflowDraft,
    );
    await expect(repository.load(scope, nlDraft.key)).resolves.toEqual(nlDraft);
    const storedWorkflow = port.put.mock.calls[0]![0] as {
      envelope: { expiresAt: string; issuedAt: string };
    };
    expect(storedWorkflow.envelope).toMatchObject({
      expiresAt: "2026-08-15T10:00:00.000Z",
      issuedAt: "2026-08-14T10:00:00.000Z",
    });
    expect(
      Date.parse(storedWorkflow.envelope.expiresAt) -
        Date.parse(storedWorkflow.envelope.issuedAt),
    ).toBe(24 * 60 * 60 * 1_000);
  });

  it("merges a departing dirty patch after queued same-key saves", async () => {
    const port = createMemoryPort();
    const repository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: port,
    });
    const defaultValues = {
      ...nlDraft.values,
      expectedOutputs: [
        { description: "Default decision", kind: "decision_packet" },
        { description: "Default governance", kind: "governance_summary" },
      ],
    };
    const storedDraft: ComposerDraftRecord = {
      ...nlDraft,
      values: {
        ...defaultValues,
        expectedOutputs: [
          { description: "Untouched governance", kind: "governance_summary" },
          { description: "Saved decision", kind: "decision_packet" },
        ],
      },
    };
    await repository.save(scope, storedDraft);
    const physicalKey = port.put.mock.calls[0]![0].key;
    const storedAtStart = port.records.get(physicalKey);
    const initialRead = deferred<unknown>();
    port.get.mockImplementationOnce(() => initialRead.promise);

    const initialLoad = repository.load(scope, nlDraft.key);
    const concurrentDraft: ComposerDraftRecord = {
      ...storedDraft,
      updatedAt: nlDraft.updatedAt + 1,
      values: { ...storedDraft.values, domainHint: "concurrent update" },
    };
    const concurrentSave = repository.save(scope, concurrentDraft);
    const departingDraft: ComposerDraftRecord = {
      ...nlDraft,
      values: { ...defaultValues, nlRequest: "" },
    };
    const departingMerge = repository.mergeAndSave(
      scope,
      departingDraft,
      {
        ...defaultValues,
        nlRequest: "Typed before leaving",
        expectedOutputs: [
          { description: "Typed decision", kind: "decision_packet" },
          { description: "Default governance", kind: "governance_summary" },
        ],
      },
      { nlRequest: true, expectedOutputs: [{ description: true }] },
    );

    expect(port.put).toHaveBeenCalledTimes(1);
    initialRead.resolve(storedAtStart);
    await expect(initialLoad).resolves.toEqual(storedDraft);
    await expect(concurrentSave).resolves.toBe(true);
    await expect(departingMerge).resolves.toBe(true);

    await expect(repository.load(scope, nlDraft.key)).resolves.toMatchObject({
      values: {
        domainHint: "concurrent update",
        nlRequest: "Typed before leaving",
        expectedOutputs: [
          {
            description: "Untouched governance",
            kind: "governance_summary",
          },
          { description: "Typed decision", kind: "decision_packet" },
        ],
      },
    });
  });

  it("writes only for confirmed absence and refuses unavailable or invalid records", async () => {
    const missingPort = createMemoryPort();
    const missingRepository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: missingPort,
    });
    const departingDraft: ComposerDraftRecord = {
      ...nlDraft,
      values: { ...nlDraft.values, nlRequest: "" },
    };
    const currentValues = {
      ...nlDraft.values,
      nlRequest: "Typed before leaving",
    };
    await expect(
      missingRepository.loadResult(scope, nlDraft.key),
    ).resolves.toEqual({ status: "missing" });
    await expect(
      missingRepository.mergeAndSave(scope, departingDraft, currentValues, {
        nlRequest: true,
      }),
    ).resolves.toBe(true);
    await expect(
      missingRepository.load(scope, nlDraft.key),
    ).resolves.toMatchObject({
      values: {
        domainHint: "custom",
        nlRequest: "Typed before leaving",
      },
    });

    const failedReadPort = createMemoryPort();
    failedReadPort.get.mockRejectedValue(new Error("IndexedDB unavailable"));
    const failedReadRepository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: failedReadPort,
    });
    await expect(
      failedReadRepository.loadResult(scope, nlDraft.key),
    ).resolves.toEqual({ status: "unavailable" });
    await expect(
      failedReadRepository.mergeAndSave(scope, departingDraft, currentValues, {
        nlRequest: true,
      }),
    ).resolves.toBe(false);
    expect(failedReadPort.put).not.toHaveBeenCalled();

    const invalidPort = createMemoryPort();
    const invalidRepository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: invalidPort,
    });
    await invalidRepository.save(scope, nlDraft);
    const physicalKey = invalidPort.put.mock.calls[0]![0].key;
    const invalidRecord = { envelope: { invalid: true }, key: physicalKey };
    invalidPort.records.set(physicalKey, invalidRecord);
    await expect(
      invalidRepository.loadResult(scope, nlDraft.key),
    ).resolves.toEqual({ status: "unavailable" });
    await expect(
      invalidRepository.mergeAndSave(scope, departingDraft, currentValues, {
        nlRequest: true,
      }),
    ).resolves.toBe(false);
    expect(invalidPort.records.get(physicalKey)).toBe(invalidRecord);
    expect(invalidPort.put).toHaveBeenCalledTimes(1);
  });

  it("keeps launch-level budget refinements when saving natural-language drafts", async () => {
    const port = createMemoryPort();
    const repository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: port,
    });
    const invalidNlDraft: ComposerDraftRecord = {
      ...nlDraft,
      values: {
        ...nlDraft.values,
        runBudgetScope: "metered_paid_producers_and_bounded_candidate",
        runBudgetUsd: "",
      },
    };

    await expect(repository.save(scope, invalidNlDraft)).resolves.toBe(false);
    expect(port.put).not.toHaveBeenCalled();
  });

  it("serializes a pending save before a same-key delete", async () => {
    const records = new Map<string, unknown>();
    let releasePut: (() => void) | undefined;
    let signalPutStarted: (() => void) | undefined;
    const putStarted = new Promise<void>((resolve) => {
      signalPutStarted = resolve;
    });
    const database = {
      delete: vi.fn(async (key: string) => {
        records.delete(key);
      }),
      get: vi.fn(async (key: string) => records.get(key)),
      put: vi.fn((record: { envelope: unknown; key: string }) => {
        signalPutStarted?.();
        return new Promise<void>((resolve) => {
          releasePut = () => {
            records.set(record.key, record);
            resolve();
          };
        });
      }),
    };
    const repository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database,
    });

    const save = repository.save(scope, workflowDraft);
    await putStarted;
    const remove = repository.delete(scope, workflowDraft.key);

    expect(database.delete).not.toHaveBeenCalled();
    releasePut?.();
    await expect(save).resolves.toBe(true);
    await expect(remove).resolves.toBe(true);
    expect(database.delete).toHaveBeenCalledTimes(1);
    await expect(repository.load(scope, workflowDraft.key)).resolves.toBeNull();
    expect(records).toEqual(new Map());
  });

  it("round-trips exact in-progress workflow and natural-language defaults before launch admission", async () => {
    const port = createMemoryPort();
    const repository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: port,
    });

    await expect(repository.save(scope, partialWorkflowDraft)).resolves.toBe(
      true,
    );
    await expect(repository.save(scope, partialNlDraft)).resolves.toBe(true);
    await expect(
      repository.load(scope, partialWorkflowDraft.key),
    ).resolves.toEqual(partialWorkflowDraft);
    await expect(repository.load(scope, partialNlDraft.key)).resolves.toEqual(
      partialNlDraft,
    );
  });

  it("rejects blank stored model identifiers while allowing an empty in-progress selection", async () => {
    const port = createMemoryPort();
    const repository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: port,
    });
    await repository.save(scope, nlDraft);
    const physicalKey = port.put.mock.calls[0]![0].key as string;
    const valid = port.records.get(physicalKey) as {
      envelope: Record<string, unknown>;
      key: string;
    };

    for (const modelId of ["", "   "]) {
      const stored = {
        ...valid,
        envelope: {
          ...valid.envelope,
          encodedPayload: {
            ...nlDraft,
            values: { ...nlDraft.values, selectedLlmModels: [modelId] },
          },
        },
      };
      port.records.set(physicalKey, stored);
      await expect(repository.load(scope, nlDraft.key)).resolves.toBeNull();
      expect(port.records.get(physicalKey)).toBe(stored);
    }
    expect(port.put).toHaveBeenCalledTimes(1);
  });

  it("fails closed without rewriting legacy, foreign, expired, copied, or codec-invalid bytes", async () => {
    const port = createMemoryPort();
    const repository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: port,
    });
    await repository.save(scope, workflowDraft);
    const physicalKey = port.put.mock.calls[0]![0].key as string;
    const valid = port.records.get(physicalKey) as {
      envelope: Record<string, unknown>;
      key: string;
    };
    const cases: Array<[string, unknown]> = [
      ["legacy", workflowDraft],
      ["malformed", { key: physicalKey, envelope: "not-an-envelope" }],
      ["extra wrapper field", { ...valid, extra: true }],
      [
        "wrong version",
        { ...valid, envelope: { ...valid.envelope, version: 2 } },
      ],
      [
        "expired",
        {
          ...valid,
          envelope: {
            ...valid.envelope,
            expiresAt: "2026-08-14T09:59:59.999Z",
            issuedAt: "2026-08-13T09:59:59.999Z",
          },
        },
      ],
      [
        "prior tenant",
        { ...valid, envelope: { ...valid.envelope, tenantId: "tenant-prior" } },
      ],
      [
        "prior user",
        { ...valid, envelope: { ...valid.envelope, userId: "reviewer-prior" } },
      ],
      [
        "future issued",
        {
          ...valid,
          envelope: {
            ...valid.envelope,
            expiresAt: "2026-08-15T10:00:00.001Z",
            issuedAt: "2026-08-14T10:00:00.001Z",
          },
        },
      ],
      [
        "copied slot",
        { ...valid, envelope: { ...valid.envelope, slot: "workflow:new" } },
      ],
      [
        "extended ttl",
        {
          ...valid,
          envelope: {
            ...valid.envelope,
            expiresAt: "2026-08-15T10:00:00.001Z",
          },
        },
      ],
      [
        "invalid codec",
        {
          ...valid,
          envelope: {
            ...valid.envelope,
            encodedPayload: { ...workflowDraft, values: { not: "a form" } },
          },
        },
      ],
    ];

    for (const [_label, raw] of cases) {
      port.records.set(physicalKey, raw);
      await expect(
        repository.load(scope, workflowDraft.key),
      ).resolves.toBeNull();
      expect(port.records.get(physicalKey)).toBe(raw);
    }
    expect(port.put).toHaveBeenCalledTimes(1);
  });

  it("contains IndexedDB failures and refuses to leave a caller-supplied expiry seam", async () => {
    const database = {
      delete: vi.fn(async () => {
        throw new Error("delete unavailable");
      }),
      get: vi.fn(async () => {
        throw new Error("get unavailable");
      }),
      put: vi.fn(async () => {
        throw new Error("put unavailable");
      }),
    };
    const repository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database,
    });

    await expect(repository.load(scope, workflowDraft.key)).resolves.toBeNull();
    await expect(repository.save(scope, workflowDraft)).resolves.toBe(false);
    await expect(repository.delete(scope, workflowDraft.key)).resolves.toBe(
      false,
    );
  });

  it("contains owner clock failures at the async composer boundary", async () => {
    const port = createMemoryPort();
    const validRepository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: port,
    });
    await validRepository.save(scope, workflowDraft);
    const clockFailureRepository = createComposerDraftRepository({
      clock: () => {
        throw new Error("clock unavailable");
      },
      database: port,
    });

    await expect(
      clockFailureRepository.load(scope, workflowDraft.key),
    ).resolves.toBeNull();
    await expect(
      clockFailureRepository.save(scope, workflowDraft),
    ).resolves.toBe(false);
    expect(port.put).toHaveBeenCalledTimes(1);
  });

  it("contains real composer codec exceptions without writing or replacing stored bytes", async () => {
    const port = createMemoryPort();
    const repository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: port,
    });
    await repository.save(scope, workflowDraft);
    const physicalKey = port.put.mock.calls[0]![0].key as string;
    const valid = port.records.get(physicalKey) as {
      envelope: Record<string, unknown>;
      key: string;
    };
    const hostilePayload = new Proxy(
      {},
      {
        get() {
          throw new Error("codec input unavailable");
        },
      },
    );
    const hostileStored = {
      ...valid,
      envelope: { ...valid.envelope, encodedPayload: hostilePayload },
    };
    port.records.set(physicalKey, hostileStored);

    await expect(repository.load(scope, workflowDraft.key)).resolves.toBeNull();
    expect(port.records.get(physicalKey)).toBe(hostileStored);
    await expect(
      repository.save(scope, hostilePayload as unknown as ComposerDraftRecord),
    ).resolves.toBe(false);
    expect(port.put).toHaveBeenCalledTimes(1);
  });
});

it("merges a changed output by its unique kind and preserves sibling rows", async () => {
  const port = createMemoryPort();
  const repository = createComposerDraftRepository({
    clock: () => new Date("2026-08-14T10:00:00.000Z"),
    database: port,
  });
  const defaultOutputs = [
    { description: "Default decision", kind: "decision_packet" },
    { description: "Default governance", kind: "governance_summary" },
  ];
  const savedDraft: ComposerDraftRecord = {
    ...nlDraft,
    values: {
      ...nlDraft.values,
      expectedOutputs: [
        { description: "Untouched governance", kind: "governance_summary" },
        { description: "Saved decision", kind: "decision_packet" },
      ],
    },
  };
  const defaultsDraft: ComposerDraftRecord = {
    ...nlDraft,
    values: { ...nlDraft.values, expectedOutputs: defaultOutputs },
  };
  const currentValues = {
    ...defaultsDraft.values,
    expectedOutputs: [
      { description: "Edited decision", kind: "decision_packet" },
      { description: "Default governance", kind: "governance_summary" },
    ],
  };

  await repository.save(scope, savedDraft);
  await expect(
    repository.mergeAndSave(scope, defaultsDraft, currentValues, {
      expectedOutputs: [{ description: true }],
    }),
  ).resolves.toBe(true);
  await expect(repository.load(scope, nlDraft.key)).resolves.toMatchObject({
    values: {
      expectedOutputs: [
        {
          description: "Untouched governance",
          kind: "governance_summary",
        },
        { description: "Edited decision", kind: "decision_packet" },
      ],
    },
  });
});

it("withholds dirty rows when a stored array has no safe correspondence", async () => {
  const port = createMemoryPort();
  const repository = createComposerDraftRepository({
    clock: () => new Date("2026-08-14T10:00:00.000Z"),
    database: port,
  });
  const storedConstraints = [
    { rule: "Saved legal", scope: "legal", severity: "blocker" },
    { rule: "Saved budget", scope: "budget", severity: "warning" },
  ];
  const savedDraft: ComposerDraftRecord = {
    ...nlDraft,
    values: {
      ...nlDraft.values,
      governanceConstraints: storedConstraints,
    },
  };
  const defaultsDraft: ComposerDraftRecord = {
    ...nlDraft,
    values: {
      ...nlDraft.values,
      governanceConstraints: [
        { rule: "Default legal", scope: "legal", severity: "blocker" },
        { rule: "Default budget", scope: "budget", severity: "warning" },
      ],
    },
  };
  const currentValues = {
    ...defaultsDraft.values,
    governanceConstraints: [
      { rule: "Edited legal", scope: "legal", severity: "blocker" },
      { rule: "Default budget", scope: "budget", severity: "warning" },
    ],
  };

  await repository.save(scope, savedDraft);
  await expect(
    repository.mergeAndSave(scope, defaultsDraft, currentValues, {
      governanceConstraints: [{ rule: true }],
    }),
  ).resolves.toBe(false);
  expect(port.put).toHaveBeenCalledTimes(1);
  await expect(repository.load(scope, nlDraft.key)).resolves.toMatchObject({
    values: { governanceConstraints: storedConstraints },
  });
});
