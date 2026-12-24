import type { WorkflowLaunchFormInputValues } from "@/features/composer/domain/forms";
import {
  buildComposerDraftKey,
  createComposerDraftRepository,
  type ComposerDraftDatabasePort,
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
    selectedLlmModels: ["openai_primary"],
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
    listByPrefix: vi.fn(async (prefix: string) =>
      [...records.values()].filter(
        (record): record is { key: string; envelope: unknown } =>
          record !== null &&
          typeof record === "object" &&
          "key" in record &&
          typeof record.key === "string" &&
          record.key.startsWith(prefix),
      ),
    ),
    put: vi.fn(async (record: { envelope: unknown; key: string }) => {
      records.set(record.key, record);
    }),
    records,
  };
}

function createSharedDraftPort() {
  const port = createMemoryPort();
  let tail = Promise.resolve();
  const update: NonNullable<ComposerDraftDatabasePort["update"]> = (
    key,
    decide,
  ) => {
    const operation = tail.then(async () => {
      const decision = decide(structuredClone(port.records.get(key)));
      if ("nextEnvelope" in decision) {
        await port.put({ key, envelope: decision.nextEnvelope });
      }
      return decision.result;
    });
    tail = operation.then(
      () => undefined,
      () => undefined,
    );
    return operation;
  };
  return { ...port, update };
}

function deferred<Value>() {
  let resolve: (value: Value) => void = () => undefined;
  const promise = new Promise<Value>((resolvePromise) => {
    resolve = resolvePromise;
  });
  return { promise, resolve };
}

describe("composerDraftRepository", () => {
  it("round-trips only the exact framing pointer and keeps it on server readback", async () => {
    const repository = createComposerDraftRepository({
      database: createSharedDraftPort(),
    });
    const pointer = {
      caseId: "case-1",
      frameId: "eligible-reach",
      frameScopeRef: `sha256:${"b".repeat(64)}`,
      revisionRef: {
        artifact_id: "revision-1",
        kind: "polisyos.problem_framing.revision.v2",
        manifest_profile_sha256: `sha256:${"a".repeat(64)}`,
        media_type: "application/json",
      },
    };
    const draft = { ...nlDraft, problemFramingSelection: pointer };

    expect(await repository.save(scope, draft)).toBe(true);

    const loaded = await repository.loadResult(scope, draft.key);
    expect(loaded).toEqual({ status: "found", draft });
  });
  it("builds stable logical keys for new and cloned drafts", () => {
    expect(buildComposerDraftKey("workflow", null)).toBe("workflow:new");
    expect(buildComposerDraftKey("nl", "run-7")).toBe("nl:run-7");
  });

  it("lists only current, valid drafts inside the verified owner prefix without rewriting storage", async () => {
    const database = createMemoryPort();
    const expiredRepository = createComposerDraftRepository({
      clock: () => new Date("2026-10-01T00:00:00.000Z"),
      database,
    });
    const expiredDraft: ComposerDraftRecord = {
      ...nlDraft,
      fromRunId: "run-expired",
      key: "nl:run-expired",
    };
    expect(await expiredRepository.save(scope, expiredDraft)).toBe(true);

    const repository = createComposerDraftRepository({
      clock: () => new Date("2026-11-02T00:00:00.000Z"),
      database,
    });
    const otherOwner = { tenantId: "tenant-a", userId: "reviewer-b" };
    expect(await repository.save(scope, nlDraft)).toBe(true);
    expect(await repository.save(scope, workflowDraft)).toBe(true);
    expect(await repository.save(otherOwner, nlDraft)).toBe(true);
    const malformedPhysicalKey =
      "polisyos.authority-local-state.v1:composer-draft:tenant-a:reviewer-a:nl%3Abroken";
    database.records.set(malformedPhysicalKey, {
      key: malformedPhysicalKey,
      envelope: { family: "composer-draft", version: 0 },
    });
    const before = structuredClone([...database.records.entries()]);

    const result = await repository.list(scope);

    expect(result).toEqual({
      status: "available",
      drafts: [nlDraft, workflowDraft],
    });
    expect(database.listByPrefix).toHaveBeenCalledExactlyOnceWith(
      "polisyos.authority-local-state.v1:composer-draft:tenant-a:reviewer-a:",
    );
    expect([...database.records.entries()]).toEqual(before);
  });

  it("returns unavailable when scope, owner-range reads, or the local database are unavailable", async () => {
    const database = createMemoryPort();
    const repository = createComposerDraftRepository({ database });

    await expect(repository.list(null)).resolves.toEqual({
      status: "unavailable",
    });
    expect(database.listByPrefix).not.toHaveBeenCalled();

    database.listByPrefix.mockRejectedValueOnce(new Error("read failed"));
    await expect(repository.list(scope)).resolves.toEqual({
      status: "unavailable",
    });
  });

  it("merges concurrent same-scope field edits and follows a reordered output's stable kind", async () => {
    const database = createSharedDraftPort();
    const open = () =>
      createComposerDraftRepository({
        clock: () => new Date("2026-08-14T10:00:00.000Z"),
        database,
      });
    const firstTab = open();
    const secondTab = open();
    const initial = {
      ...nlDraft.values,
      expectedOutputs: [
        { description: "Decision", kind: "decision_packet" },
        { description: "Governance", kind: "governance_summary" },
      ],
    };
    await expect(
      firstTab.save(scope, { ...nlDraft, values: initial }),
    ).resolves.toBe(true);
    const [firstBaseline, secondBaseline] = await Promise.all([
      firstTab.loadResult(scope, nlDraft.key),
      secondTab.loadResult(scope, nlDraft.key),
    ]);
    const outcomes = await Promise.all([
      firstTab.saveChanges(
        scope,
        firstBaseline,
        {
          ...nlDraft,
          values: {
            ...initial,
            nlRequest: "Question edited in the first tab",
            expectedOutputs: [
              { description: "Governance", kind: "governance_summary" },
              { description: "New decision", kind: "decision_packet" },
            ],
          },
        },
        initial,
      ),
      secondTab.saveChanges(
        scope,
        secondBaseline,
        {
          ...nlDraft,
          values: {
            ...initial,
            domainHint: "Energy",
            expectedOutputs: [
              { description: "Decision", kind: "decision_packet" },
              { description: "New governance", kind: "governance_summary" },
            ],
          },
        },
        initial,
      ),
    ]);

    expect(outcomes.map(({ status }) => status)).toEqual(["saved", "saved"]);
    await expect(open().load(scope, nlDraft.key)).resolves.toMatchObject({
      values: {
        nlRequest: "Question edited in the first tab",
        domainHint: "Energy",
        expectedOutputs: [
          { description: "New governance", kind: "governance_summary" },
          { description: "New decision", kind: "decision_packet" },
        ],
      },
    });
    expect(database.put).toHaveBeenCalledTimes(3);
  });

  it("returns both same-field choices and keeps the stored bytes through a stale resolution", async () => {
    const database = createSharedDraftPort();
    const open = () =>
      createComposerDraftRepository({
        clock: () => new Date(nlDraft.updatedAt),
        database,
      });
    const firstTab = open();
    const secondTab = open();
    await firstTab.save(scope, nlDraft);
    const firstBaseline = await firstTab.loadResult(scope, nlDraft.key);
    const secondBaseline = await secondTab.loadResult(scope, nlDraft.key);

    const firstEdit = {
      ...nlDraft,
      values: { ...nlDraft.values, nlRequest: "First tab" },
    };
    const firstSave = await firstTab.saveChanges(
      scope,
      firstBaseline,
      firstEdit,
      nlDraft.values,
    );
    expect(firstSave.status).toBe("saved");
    if (firstSave.status !== "saved") {
      throw new Error("First draft did not commit");
    }
    expect(firstSave.current.draft.updatedAt).toBe(nlDraft.updatedAt);

    const secondEdit = {
      ...nlDraft,
      values: {
        ...nlDraft.values,
        nlRequest: "Second tab",
        domainHint: "Energy",
      },
    };
    const storedBytes = JSON.stringify([...database.records.values()]);
    const conflict = await secondTab.saveChanges(
      scope,
      secondBaseline,
      secondEdit,
      nlDraft.values,
    );
    expect(conflict).toMatchObject({
      status: "conflict",
      reason: "fields",
      conflicts: [
        { path: ["nlRequest"], local: "Second tab", stored: "First tab" },
      ],
      values: { nlRequest: "First tab", domainHint: "Energy" },
    });
    expect(JSON.stringify([...database.records.values()])).toBe(storedBytes);
    expect(database.put).toHaveBeenCalledTimes(2);
    if (conflict.status !== "conflict" || conflict.reason !== "fields") {
      throw new Error("Expected a field conflict");
    }

    await firstTab.saveChanges(
      scope,
      firstSave.current,
      {
        ...firstEdit,
        values: { ...firstEdit.values, nlRequest: "First tab advanced" },
      },
      nlDraft.values,
    );
    const advancedBytes = JSON.stringify([...database.records.values()]);
    const resolution = {
      ...secondEdit,
      values: { ...conflict.values, nlRequest: "Second tab" },
    };
    const staleResolution = await secondTab.saveChanges(
      scope,
      conflict.current,
      resolution,
      nlDraft.values,
    );
    expect(staleResolution).toMatchObject({
      status: "conflict",
      reason: "fields",
      conflicts: [
        {
          path: ["nlRequest"],
          local: "Second tab",
          stored: "First tab advanced",
        },
      ],
    });
    expect(JSON.stringify([...database.records.values()])).toBe(advancedBytes);
    expect(database.put).toHaveBeenCalledTimes(3);
    if (
      staleResolution.status !== "conflict" ||
      staleResolution.reason !== "fields"
    ) {
      throw new Error("Expected a newly conflicting revision");
    }

    await expect(
      secondTab.saveChanges(
        scope,
        staleResolution.current,
        resolution,
        nlDraft.values,
      ),
    ).resolves.toMatchObject({ status: "saved" });
    await expect(open().load(scope, nlDraft.key)).resolves.toMatchObject({
      values: { nlRequest: "Second tab", domainHint: "Energy" },
    });
    await expect(
      secondTab.saveChanges(
        scope,
        staleResolution.current,
        resolution,
        nlDraft.values,
      ),
    ).resolves.toMatchObject({ status: "unchanged" });
    expect(database.put).toHaveBeenCalledTimes(4);
  });

  it("merges edits from confirmed common defaults and refuses to resurrect a removed draft", async () => {
    const database = createSharedDraftPort();
    const open = () => createComposerDraftRepository({ database });
    const firstTab = open();
    const secondTab = open();
    const [firstBaseline, secondBaseline] = await Promise.all([
      firstTab.loadResult(scope, workflowDraft.key),
      secondTab.loadResult(scope, workflowDraft.key),
    ]);
    expect(firstBaseline).toEqual({ status: "missing" });
    expect(secondBaseline).toEqual({ status: "missing" });
    const firstEdit = {
      ...workflowDraft,
      values: { ...workflowDraft.values, executionIntent: "First tab intent" },
    };
    const secondEdit = {
      ...workflowDraft,
      values: {
        ...workflowDraft.values,
        customParams: [{ key: "a", value: "b" }],
      },
    };
    const [first, second] = await Promise.all([
      firstTab.saveChanges(
        scope,
        firstBaseline,
        firstEdit,
        workflowDraft.values,
      ),
      secondTab.saveChanges(
        scope,
        secondBaseline,
        secondEdit,
        workflowDraft.values,
      ),
    ]);
    expect(first.status).toBe("saved");
    expect(second).toMatchObject({
      status: "saved",
      current: {
        draft: {
          values: {
            executionIntent: "First tab intent",
            customParams: [{ key: "a", value: "b" }],
          },
        },
      },
    });
    if (second.status !== "saved") {
      throw new Error("Second draft did not commit");
    }

    await expect(firstTab.delete(scope, workflowDraft.key)).resolves.toBe(true);
    await expect(
      secondTab.saveChanges(
        scope,
        second.current,
        secondEdit,
        workflowDraft.values,
      ),
    ).resolves.toEqual({
      status: "conflict",
      reason: "removed",
      current: { status: "missing" },
    });
    await expect(open().load(scope, workflowDraft.key)).resolves.toBeNull();
    expect(database.put).toHaveBeenCalledTimes(2);
  });

  it("refuses an unissued or wrong-scope baseline and protects malformed stored records", async () => {
    const database = createSharedDraftPort();
    const repository = createComposerDraftRepository({ database });
    const firstDraft = {
      ...workflowDraft,
      values: { ...workflowDraft.values },
    };
    const edit = {
      ...firstDraft,
      values: { ...firstDraft.values, executionIntent: "Edited" },
    };
    await repository.save(scope, firstDraft);
    const observed = await repository.loadResult(scope, workflowDraft.key);
    const physicalKey = database.put.mock.calls[0]![0].key;

    await expect(
      repository.saveChanges(scope, { ...observed }, edit, firstDraft.values),
    ).resolves.toEqual({ status: "unavailable" });
    await expect(
      repository.saveChanges(
        { ...scope, userId: "other-user" },
        observed,
        edit,
        firstDraft.values,
      ),
    ).resolves.toEqual({ status: "unavailable" });

    const malformed = { key: physicalKey, envelope: { invalid: true } };
    database.records.set(physicalKey, malformed);
    await expect(
      repository.saveChanges(scope, observed, edit, firstDraft.values),
    ).resolves.toEqual({ status: "unavailable" });
    expect(database.records.get(physicalKey)).toEqual(malformed);
    expect(database.put).toHaveBeenCalledTimes(1);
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

  it("round-trips incomplete natural-language text and budget fields through a fresh repository", async () => {
    const port = createMemoryPort();
    const repository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: port,
    });
    const incompleteNlDraft: ComposerDraftRecord = {
      ...nlDraft,
      values: {
        ...nlDraft.values,
        nlRequest: "",
        runBudgetScope: "metered_paid_producers_and_bounded_candidate",
        runBudgetUsd: "",
        selectedLlmModels: [],
      },
    };

    await expect(repository.save(scope, incompleteNlDraft)).resolves.toBe(true);

    const freshRepository = createComposerDraftRepository({
      clock: () => new Date("2026-08-14T10:00:00.000Z"),
      database: port,
    });
    await expect(
      freshRepository.loadResult(scope, incompleteNlDraft.key),
    ).resolves.toEqual({ status: "found", draft: incompleteNlDraft });

    const unexpectedField = structuredClone(incompleteNlDraft);
    Reflect.set(unexpectedField, "unexpected", true);
    await expect(repository.save(scope, unexpectedField)).resolves.toBe(false);

    const unsupportedScope = structuredClone(incompleteNlDraft);
    Reflect.set(unsupportedScope.values, "runBudgetScope", "unbounded");
    await expect(repository.save(scope, unsupportedScope)).resolves.toBe(false);
    expect(port.put).toHaveBeenCalledTimes(1);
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
