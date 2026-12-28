import {
  ControlPreAdmissionRecoveryError,
  createControlPreAdmissionRecoveryRepository,
  type ControlPreAdmissionRecoveryPort,
  type ControlPreAdmissionRecoveryScope,
} from "./controlPreAdmissionRecovery";
import {
  controlPreAdmissionAttemptResponseSchema,
  type ControlPreAdmissionAttemptResponse,
} from "./validators";

const scope: ControlPreAdmissionRecoveryScope = {
  tenantId: "tenant-a",
  cellId: "cell-a",
  userId: "principal-a",
};
const request = {
  nl_request: "Assess the policy",
  execution_profile: "research",
};
const parentRequest = {
  ...request,
  context: {
    locale_preference: "en",
    dynamic_text_policy: "source_text_only",
  },
};
const programReviewChoice = {
  parent_job_id: "job-parent",
  review_ref: {
    artifact_id: `sha256:${"1".repeat(64)}`,
    kind: "runtime.quality.program_composition_review",
    media_type: "application/json",
    manifest_profile_sha256: `sha256:${"2".repeat(64)}`,
  },
  member_ids: ["measure-a", "measure-b"],
};
const programChoiceParentRequest = {
  request: "Assess the policy",
  domain_hint: "public-health",
  llm_profile_ids: ["qwen3_235b_gonka"],
  execution_plan: {
    operator_intent: null,
    require_preflight: false,
    auto_materialization: false,
  },
  context: {
    locale_preference: "en",
    dynamic_text_policy: "source_text_only",
  },
};

function requestWithProgramChoice(
  base: Record<string, unknown> = parentRequest,
) {
  return {
    ...base,
    context: {
      ...(base.context as Record<string, unknown>),
      program_review_choice: programReviewChoice,
    },
  };
}

function memoryPort(): ControlPreAdmissionRecoveryPort & {
  records: Map<string, unknown>;
} {
  const records = new Map<string, unknown>();
  return {
    records,
    read: async (key) => records.get(key),
    update: async (key, update) => {
      const value = update(records.get(key));
      records.set(key, value);
      return value;
    },
  };
}

function response(
  status: ControlPreAdmissionAttemptResponse["status"],
  jobId: string | null = null,
  profile: "dev" | "research" | "governed" | "production" = "research",
  terminalObservation: ControlPreAdmissionAttemptResponse["producer_event_observation"] = "complete",
): ControlPreAdmissionAttemptResponse {
  const timestamp = "2026-10-12T10:00:00Z";
  const serious = profile !== "dev";
  const statuses: ControlPreAdmissionAttemptResponse["history"][number]["event_type"][] =
    status === "started"
      ? ["started"]
      : status === "settled"
        ? ["started", "settled"]
        : status === "admitted"
          ? serious
            ? ["started", "settled", "admitted"]
            : ["started", "admitted"]
          : terminalObservation === "complete" && serious
            ? ["started", "settled", status]
            : status === "refused" &&
                terminalObservation === "unavailable" &&
                serious
              ? ["started", "settled", status]
              : ["started", status];
  const events: ControlPreAdmissionAttemptResponse["history"] = statuses.map(
    (eventType, index) => {
      const hasSettlement =
        statuses.includes("settled") && index >= statuses.indexOf("settled");
      const isTerminal =
        index === statuses.length - 1 &&
        ["refused", "cancelled", "failed"].includes(eventType);
      const observation: ControlPreAdmissionAttemptResponse["producer_event_observation"] =
        isTerminal
          ? terminalObservation
          : hasSettlement
            ? "complete"
            : "not_applicable";
      const noCallReason: ControlPreAdmissionAttemptResponse["producer_no_call_reason"] =
        observation === "no_call" ? "provider_preflight_not_started" : null;
      const refs =
        hasSettlement || observation === "complete" ? ["producer-event-a"] : [];
      return {
        event_id: `event-${eventType}-${index + 1}`,
        sequence: index + 1,
        event_type: eventType,
        observed_at: timestamp,
        producer_event_ids: refs,
        producer_event_observation: observation,
        producer_no_call_reason: noCallReason,
        failure_code: isTerminal
          ? observation === "no_call"
            ? "provider_preflight_not_started"
            : `provider_${eventType}`
          : null,
        job_id: index === statuses.length - 1 ? jobId : null,
      };
    },
  );
  const aggregateObservation: ControlPreAdmissionAttemptResponse["producer_event_observation"] =
    events.some((event) => event.producer_event_observation === "unavailable")
      ? "unavailable"
      : events.some((event) => event.producer_event_observation === "complete")
        ? "complete"
        : events.some((event) => event.producer_event_observation === "no_call")
          ? "no_call"
          : "not_applicable";
  return {
    meta: {
      generated_at: timestamp,
      request_id: "request-a",
      source_kinds: [],
    },
    owner_binding: {
      purpose: "control.nl_pre_admission.v1",
      scope_kind: "route",
      scope_id: "control.runs.nl",
      tenant_id: scope.tenantId,
      cell_id: scope.cellId,
      actor_subject_sha256:
        "d864423f4b34667b61e3d3aa7ad3748a3fb9ebf260012e2a87b796ce9b458f8e",
      run_id: "run-a",
      intent_id: "a".repeat(32),
      body_sha256: "b".repeat(64),
      request_content_sha256: `sha256:${"c".repeat(64)}`,
      effective_execution_profile: profile,
    },
    attempt_id: "a".repeat(32),
    intent_sha256: "b".repeat(64),
    status,
    run_id: "run-a",
    job_id: jobId,
    effective_execution_profile: profile,
    producer_event_ids: [
      ...new Set(events.flatMap((event) => event.producer_event_ids)),
    ].sort(),
    producer_event_observation: aggregateObservation,
    producer_no_call_reason:
      aggregateObservation === "no_call"
        ? "provider_preflight_not_started"
        : null,
    failure_code:
      aggregateObservation === "no_call"
        ? "provider_preflight_not_started"
        : null,
    created_at: timestamp,
    updated_at: timestamp,
    history: events,
  };
}

async function observeCurrent(
  repository: ReturnType<typeof createControlPreAdmissionRecoveryRepository>,
  attempt: ControlPreAdmissionAttemptResponse,
) {
  const observed = await repository.read(scope);
  if (!observed) throw new Error("Expected a recovery record");
  const result = await repository.observe(scope, attempt, observed);
  if (!result) throw new Error("Expected the same launch generation");
  return result;
}

async function observeAdmittedProgramParent(
  repository: ReturnType<typeof createControlPreAdmissionRecoveryRepository>,
  base: Record<string, unknown> = programChoiceParentRequest,
  jobId = programReviewChoice.parent_job_id,
) {
  const launch = await repository.claim(scope, base);
  const admitted = await observeCurrent(
    repository,
    response("admitted", jobId, "dev", "not_applicable"),
  );
  return { launch, admitted };
}

describe("control pre-admission recovery repository", () => {
  it("keeps two verified issuers separate when every visible subject field matches", async () => {
    const port = memoryPort();
    const repo = createControlPreAdmissionRecoveryRepository(port);
    const a = { ...scope, controlActorRef: `sha256:${"a".repeat(64)}` };
    const b = { ...scope, controlActorRef: `sha256:${"b".repeat(64)}` };
    const first = await repo.claim(a, request);
    expect(await repo.read(b)).toBeNull();
    const other = await repo.claim(b, request);
    expect(other.idempotencyKey).not.toBe(first.idempotencyKey);
    const resumed = await createControlPreAdmissionRecoveryRepository(
      port,
    ).claim(a, request);
    expect(resumed.idempotencyKey).toBe(first.idempotencyKey);
    await expect(
      repo.claim({ ...a, controlActorRef: "" }, request),
    ).rejects.toMatchObject({
      code: "control_pre_admission_recovery_scope_not_established",
    });
    expect(port.records.size).toBe(2);
  });

  it("never replaces an unresolved legacy intent with an issuer-specific dispatch", async () => {
    const port = memoryPort();
    const repo = createControlPreAdmissionRecoveryRepository(port);
    const claimed = await repo.claim(scope, request);
    const prior = await repo.read(scope);
    expect(prior?.idempotencyKey).toEqual(claimed.idempotencyKey);
    expect(prior).not.toHaveProperty("claimId");
    const current = { ...scope, controlActorRef: `sha256:${"a".repeat(64)}` };
    expect(await repo.read(current)).toBeNull();
    await expect(repo.claim(current, request)).rejects.toMatchObject({
      code: "control_pre_admission_recovery_legacy_actor_unresolved",
    });
    expect(await repo.read(scope)).toEqual(prior);
    expect(port.records.size).toBe(1);
  });

  it("normalizes producer defaults while rejecting a missing supplied call state", () => {
    const source = response("started");
    const {
      failure_code: _failureCode,
      job_id: _jobId,
      producer_event_ids: _producerEventIds,
      producer_no_call_reason: _producerNoCallReason,
      history: sourceHistory,
      ...attemptWithoutDefaults
    } = source;
    const [firstEvent] = sourceHistory;
    if (!firstEvent) throw new Error("expected one start event");
    const {
      failure_code: _eventFailureCode,
      job_id: _eventJobId,
      producer_event_ids: _eventProducerEventIds,
      producer_no_call_reason: _eventProducerNoCallReason,
      ...eventWithoutDefaults
    } = firstEvent;
    const normalized = controlPreAdmissionAttemptResponseSchema.parse({
      ...attemptWithoutDefaults,
      history: [eventWithoutDefaults],
    });

    expect(normalized.producer_event_ids).toEqual([]);
    expect(normalized.failure_code).toBeNull();
    expect(normalized.job_id).toBeNull();
    expect(normalized.producer_no_call_reason).toBeNull();
    expect(normalized.history[0]).toMatchObject({
      producer_event_ids: [],
      producer_no_call_reason: null,
      failure_code: null,
      job_id: null,
    });
    expect(
      controlPreAdmissionAttemptResponseSchema.safeParse({
        ...attemptWithoutDefaults,
        history: [
          {
            ...eventWithoutDefaults,
            producer_event_observation: undefined,
          },
        ],
      }).success,
    ).toBe(false);
    expect(
      controlPreAdmissionAttemptResponseSchema.safeParse({
        ...source,
        producer_event_observation: "no_call",
        history: source.history.map((event) => ({
          ...event,
          producer_event_observation: "no_call",
        })),
      }).success,
    ).toBe(false);
  });
  it("reuses the exact key across repository instances without persisting body or credentials", async () => {
    const port = memoryPort();
    const first = createControlPreAdmissionRecoveryRepository(port);
    const firstRecord = await first.claim(scope, request);
    const remounted = createControlPreAdmissionRecoveryRepository(port);
    const retry = await remounted.claim(scope, request);
    const reordered = await remounted.claim(scope, {
      execution_profile: "research",
      nl_request: "Assess the policy",
    });

    expect(retry.idempotencyKey).toBe(firstRecord.idempotencyKey);
    expect(reordered.idempotencyKey).toBe(firstRecord.idempotencyKey);
    const serialized = JSON.stringify([...port.records.values()]);
    expect(serialized).toContain(firstRecord.idempotencyKey);
    expect(serialized).not.toContain("Assess the policy");
    expect(serialized).not.toContain("access_token");
    expect(serialized).toMatch(/"bodySha256":"[a-f0-9]{64}"/);
  });

  it("refuses a changed intent while the prior request has no terminal/job observation", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const first = await repository.claim(scope, request);

    await expect(
      repository.claim(scope, { ...request, nl_request: "Different policy" }),
    ).rejects.toMatchObject({
      code: "control_pre_admission_recovery_intent_unresolved",
    });
    expect((await repository.read(scope))?.idempotencyKey).toBe(
      first.idempotencyKey,
    );
  });

  it("requires an existing admitted parent before claiming a planning choice", async () => {
    const port = memoryPort();
    const repository = createControlPreAdmissionRecoveryRepository(port);
    await expect(
      repository.claim(scope, requestWithProgramChoice()),
    ).rejects.toMatchObject({
      code: "control_program_choice_parent_mismatch",
    });
    expect(port.records.size).toBe(0);

    const unresolvedRepository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    await unresolvedRepository.claim(scope, programChoiceParentRequest);
    const unresolvedUiParent = await unresolvedRepository.read(scope);
    await expect(
      unresolvedRepository.claim(
        scope,
        requestWithProgramChoice(programChoiceParentRequest),
      ),
    ).rejects.toMatchObject({
      code: "control_program_choice_parent_mismatch",
    });
    expect(await unresolvedRepository.read(scope)).toEqual(unresolvedUiParent);
  });

  it.each([
    ["request", { ...programChoiceParentRequest, request: "A changed policy" }],
    [
      "domain field",
      { ...programChoiceParentRequest, domain_hint: "education" },
    ],
    [
      "model profile",
      { ...programChoiceParentRequest, llm_profile_ids: ["another-profile"] },
    ],
  ])(
    "does not replace a parent when the %s differs from its admitted request",
    async (_field, changedRequest) => {
      const port = memoryPort();
      const repository = createControlPreAdmissionRecoveryRepository(port);
      await observeAdmittedProgramParent(repository);
      const before = await repository.read(scope);

      await expect(
        repository.claim(scope, requestWithProgramChoice(changedRequest)),
      ).rejects.toMatchObject({
        code: "control_program_choice_parent_mismatch",
      });
      expect(await repository.read(scope)).toEqual(before);
    },
  );

  it("does not attach a choice to a replaced parent job", async () => {
    const port = memoryPort();
    const repository = createControlPreAdmissionRecoveryRepository(port);
    await observeAdmittedProgramParent(
      repository,
      programChoiceParentRequest,
      "job-replaced",
    );
    const before = await repository.read(scope);

    await expect(
      repository.claim(
        scope,
        requestWithProgramChoice(programChoiceParentRequest),
      ),
    ).rejects.toMatchObject({
      code: "control_program_choice_parent_mismatch",
    });
    expect(await repository.read(scope)).toEqual(before);
  });

  it("creates one fresh child key and reuses it for an exact unresolved choice retry", async () => {
    const port = memoryPort();
    const repository = createControlPreAdmissionRecoveryRepository(port);
    const { launch: parentLaunch } =
      await observeAdmittedProgramParent(repository);
    if (!parentLaunch.idempotencyKey)
      throw new Error("expected an original request key");
    const admittedParent = await repository.read(scope);
    expect(admittedParent?.status).toBe("admitted");
    expect(admittedParent?.jobId).toBe(programReviewChoice.parent_job_id);
    expect(admittedParent?.idempotencyKey).toBeNull();

    const childRequest = requestWithProgramChoice(programChoiceParentRequest);
    await expect(
      repository.claim(scope, childRequest, parentLaunch.idempotencyKey),
    ).rejects.toMatchObject({
      code: "control_program_choice_parent_mismatch",
    });
    expect(await repository.read(scope)).toEqual(admittedParent);

    const child = await repository.claim(scope, childRequest);
    expect(child.idempotencyKey).not.toBe(parentLaunch.idempotencyKey);
    const retry = await repository.claim(scope, childRequest);
    expect(retry.idempotencyKey).toBe(child.idempotencyKey);
    expect(retry.launchGenerationId).toBe(child.launchGenerationId);
    expect(port.records.size).toBe(1);

    const persisted = JSON.stringify([...port.records.values()]);
    expect(persisted).not.toContain("Assess the policy");
    expect(persisted).not.toContain("measure-a");
    expect(persisted).toContain(child.idempotencyKey!);
  });

  it("restores the admitted parent after every tab confirms the choice was not created", async () => {
    const port = memoryPort();
    const firstTab = createControlPreAdmissionRecoveryRepository(port);
    const secondTab = createControlPreAdmissionRecoveryRepository(port);
    const { admitted: admittedParent } =
      await observeAdmittedProgramParent(firstTab);
    const childRequest = requestWithProgramChoice(programChoiceParentRequest);
    const firstLaunch = await firstTab.claim(scope, childRequest);
    const secondLaunch = await secondTab.claim(scope, childRequest);
    const childKey = firstLaunch.idempotencyKey;
    if (!childKey) throw new Error("expected the child launch key");

    expect(secondLaunch.idempotencyKey).toBe(childKey);
    const pending = await firstTab.read(scope);
    expect(pending?.noAttemptReleaseState).toMatchObject({
      pendingClaimIds: [firstLaunch.claimId, secondLaunch.claimId],
      programParent: admittedParent,
    });

    expect(
      await firstTab.releaseKnownNoAttempt(
        scope,
        childRequest,
        childKey,
        firstLaunch.claimId,
      ),
    ).toBe(false);
    expect(await firstTab.read(scope)).toMatchObject({
      noAttemptReleaseState: {
        pendingClaimIds: [secondLaunch.claimId],
        programParent: admittedParent,
      },
    });

    expect(
      await secondTab.releaseKnownNoAttempt(
        scope,
        childRequest,
        childKey,
        secondLaunch.claimId,
      ),
    ).toBe(true);
    expect(await firstTab.read(scope)).toEqual(admittedParent);

    const retry = await firstTab.claim(scope, childRequest);
    expect(retry.idempotencyKey).not.toBe(childKey);
    expect(await firstTab.read(scope)).toMatchObject({
      noAttemptReleaseState: { programParent: admittedParent },
    });

    const retryRecord = await firstTab.read(scope);
    expect(
      await firstTab.releaseKnownNoAttempt(
        scope,
        childRequest,
        childKey,
        firstLaunch.claimId,
      ),
    ).toBe(false);
    expect(await firstTab.read(scope)).toEqual(retryRecord);
  });

  it("discards the saved parent once a child attempt is observed", async () => {
    const port = memoryPort();
    const repository = createControlPreAdmissionRecoveryRepository(port);
    await observeAdmittedProgramParent(repository);
    const childRequest = requestWithProgramChoice(programChoiceParentRequest);
    const child = await repository.claim(scope, childRequest);
    const attempt = await repository.rememberAttemptId(
      scope,
      "d".repeat(32),
      child,
    );

    expect(attempt?.noAttemptReleaseState).toBe("retained");
    expect(
      await repository.releaseKnownNoAttempt(
        scope,
        childRequest,
        child.idempotencyKey!,
        child.claimId,
      ),
    ).toBe(false);
  });

  it.each([
    ["body digest", "bodySha256", "d".repeat(64)],
    ["job pointer", "jobId", "job-replaced"],
  ])(
    "rejects a saved parent with a mismatched %s on release",
    async (_label, field, value) => {
      const port = memoryPort();
      const repository = createControlPreAdmissionRecoveryRepository(port);
      await observeAdmittedProgramParent(repository);
      const childRequest = requestWithProgramChoice(programChoiceParentRequest);
      const child = await repository.claim(scope, childRequest);
      const current = await repository.read(scope);
      if (
        !current ||
        current.noAttemptReleaseState === "retained" ||
        !current.noAttemptReleaseState.programParent
      ) {
        throw new Error("expected an admitted parent recovery row");
      }
      const parent = { ...current.noAttemptReleaseState.programParent };
      Reflect.set(parent, field, value);
      port.records.set(current.scopeKey, {
        ...current,
        noAttemptReleaseState: {
          ...current.noAttemptReleaseState,
          programParent: parent,
        },
      });
      const beforeRelease = await repository.read(scope);

      await expect(
        repository.releaseKnownNoAttempt(
          scope,
          childRequest,
          child.idempotencyKey!,
          child.claimId,
        ),
      ).rejects.toMatchObject({
        code: "control_program_choice_parent_mismatch",
      });
      expect(await repository.read(scope)).toEqual(beforeRelease);
    },
  );

  it("rejects a parent recovery row with another scope or missing admitted bindings", async () => {
    for (const [field, value] of [
      ["scopeKey", "scope-other"],
      ["intentSha256", null],
      [
        "noAttemptReleaseState",
        { pendingClaimIds: ["00000000-0000-4000-8000-000000000000"] },
      ],
    ] as const) {
      const port = memoryPort();
      const repository = createControlPreAdmissionRecoveryRepository(port);
      await observeAdmittedProgramParent(repository);
      const child = await repository.claim(
        scope,
        requestWithProgramChoice(programChoiceParentRequest),
      );
      const current = await repository.read(scope);
      if (
        !current ||
        current.noAttemptReleaseState === "retained" ||
        !current.noAttemptReleaseState.programParent
      ) {
        throw new Error("expected an admitted parent recovery row");
      }
      const parent = { ...current.noAttemptReleaseState.programParent };
      Reflect.set(parent, field, value);
      port.records.set(current.scopeKey, {
        ...current,
        noAttemptReleaseState: {
          ...current.noAttemptReleaseState,
          programParent: parent,
        },
      });

      await expect(repository.read(scope)).rejects.toMatchObject({
        code: "control_pre_admission_recovery_record_invalid",
      });
      await expect(
        repository.releaseKnownNoAttempt(
          scope,
          requestWithProgramChoice(programChoiceParentRequest),
          child.idempotencyKey!,
          child.claimId,
        ),
      ).rejects.toMatchObject({
        code: "control_pre_admission_recovery_record_invalid",
      });
    }
  });

  it("retains settled event identity and releases the key only on a terminal attempt", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const started = await repository.claim(scope, request);
    await observeCurrent(repository, response("settled"));
    expect((await repository.read(scope))?.idempotencyKey).toBe(
      started.idempotencyKey,
    );

    const refused = await observeCurrent(repository, response("refused"));
    expect(refused.idempotencyKey).toBeNull();
    expect(refused.attemptId).toBe("a".repeat(32));
    expect(refused.producerEventIds).toEqual(["producer-event-a"]);
    const nextLaunch = await repository.claim(scope, request);
    expect(nextLaunch.idempotencyKey).not.toBe(started.idempotencyKey);
  });

  it("requires the bound concrete job and complete history before resolving admission", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const started = await repository.claim(scope, request);
    await expect(
      observeCurrent(repository, response("admitted")),
    ).rejects.toMatchObject({
      code: "control_pre_admission_recovery_history_invalid",
    });
    expect((await repository.read(scope))?.idempotencyKey).toBe(
      started.idempotencyKey,
    );
    const admitted = await observeCurrent(
      repository,
      response("admitted", "job-a"),
    );
    expect(admitted.idempotencyKey).toBeNull();
    expect(admitted.jobId).toBe("job-a");
    expect(admitted.intentSha256).toBe("b".repeat(64));
  });

  it("verifies an older admitted attempt without changing a newer launch record", async () => {
    const backing = memoryPort();
    let reads = 0;
    let updates = 0;
    const port: ControlPreAdmissionRecoveryPort = {
      read: async (key) => {
        reads += 1;
        return backing.read(key);
      },
      update: async (key, update) => {
        updates += 1;
        return backing.update(key, update);
      },
    };
    const repository = createControlPreAdmissionRecoveryRepository(port);
    await repository.claim(scope, request);
    const admitted = response("admitted", "job-old", "dev", "not_applicable");
    await observeCurrent(repository, admitted);
    await repository.claim(scope, { ...request, nl_request: "A newer launch" });

    const storedBefore = JSON.stringify([...backing.records.entries()]);
    reads = 0;
    updates = 0;
    await repository.verifyAdmitted(scope, admitted, {
      attemptId: admitted.attempt_id,
      jobId: "job-old",
      runId: admitted.run_id,
    });

    expect(reads).toBe(0);
    expect(updates).toBe(0);
    expect(JSON.stringify([...backing.records.entries()])).toBe(storedBefore);
  });

  it("rejects an admitted attempt bound to another actor", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const admitted = response("admitted", "job-a", "dev", "not_applicable");
    admitted.owner_binding.actor_subject_sha256 = "e".repeat(64);

    await expect(
      repository.verifyAdmitted(scope, admitted, {
        attemptId: admitted.attempt_id,
        jobId: "job-a",
        runId: admitted.run_id,
      }),
    ).rejects.toMatchObject({
      code: "control_pre_admission_recovery_owner_binding_invalid",
    });
  });

  it("rejects invalid history and a response outside the current tenant and cell", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const malformed = response("admitted", "job-a", "dev", "not_applicable");
    malformed.history[1].sequence = 3;

    await expect(
      repository.verifyAdmitted(scope, malformed, {
        attemptId: malformed.attempt_id,
        jobId: "job-a",
        runId: malformed.run_id,
      }),
    ).rejects.toMatchObject({
      code: "control_pre_admission_recovery_history_invalid",
    });

    const admitted = response("admitted", "job-a", "dev", "not_applicable");
    await expect(
      repository.verifyAdmitted({ ...scope, cellId: "cell-other" }, admitted, {
        attemptId: admitted.attempt_id,
        jobId: "job-a",
        runId: admitted.run_id,
      }),
    ).rejects.toMatchObject({
      code: "control_pre_admission_recovery_owner_binding_invalid",
    });
    await expect(
      repository.verifyAdmitted(
        { ...scope, tenantId: "tenant-other" },
        admitted,
        {
          attemptId: admitted.attempt_id,
          jobId: "job-a",
          runId: admitted.run_id,
        },
      ),
    ).rejects.toMatchObject({
      code: "control_pre_admission_recovery_owner_binding_invalid",
    });
  });

  it("requires an exact admitted attempt, job, and run pointer", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const admitted = response("admitted", "job-a", "dev", "not_applicable");
    const expected = {
      attemptId: admitted.attempt_id,
      jobId: "job-a",
      runId: admitted.run_id,
    };

    for (const mismatched of [
      { ...expected, attemptId: "c".repeat(32) },
      { ...expected, jobId: "job-other" },
      { ...expected, runId: "run-other" },
    ]) {
      await expect(
        repository.verifyAdmitted(scope, admitted, mismatched),
      ).rejects.toMatchObject({
        code: "control_pre_admission_recovery_attempt_pointer_mismatch",
      });
    }
  });

  it("rejects missing identifiers and attempts that are not admitted", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const admittedWithoutJob = response(
      "admitted",
      null,
      "dev",
      "not_applicable",
    );
    await expect(
      repository.verifyAdmitted(scope, admittedWithoutJob, {
        attemptId: admittedWithoutJob.attempt_id,
        jobId: "job-a",
        runId: admittedWithoutJob.run_id,
      }),
    ).rejects.toMatchObject({
      code: "control_pre_admission_recovery_attempt_pointer_invalid",
    });

    const settled = response("settled");
    await expect(
      repository.verifyAdmitted(scope, settled, {
        attemptId: settled.attempt_id,
        jobId: "job-a",
        runId: settled.run_id,
      }),
    ).rejects.toMatchObject({
      code: "control_pre_admission_recovery_attempt_not_admitted",
    });
    await expect(
      repository.verifyAdmitted(scope, settled, {
        attemptId: "",
        jobId: "job-a",
        runId: settled.run_id,
      }),
    ).rejects.toMatchObject({
      code: "control_pre_admission_recovery_expected_pointer_invalid",
    });
    await expect(
      repository.verifyAdmitted(
        scope,
        undefined as unknown as ControlPreAdmissionAttemptResponse,
        {
          attemptId: settled.attempt_id,
          jobId: "job-a",
          runId: settled.run_id,
        },
      ),
    ).rejects.toMatchObject({
      code: "control_pre_admission_recovery_attempt_pointer_invalid",
    });
    const malformedAttemptId = response(
      "admitted",
      "job-a",
      "dev",
      "not_applicable",
    );
    malformedAttemptId.attempt_id = "";
    await expect(
      repository.verifyAdmitted(scope, malformedAttemptId, {
        attemptId: settled.attempt_id,
        jobId: "job-a",
        runId: malformedAttemptId.run_id,
      }),
    ).rejects.toMatchObject({
      code: "control_pre_admission_recovery_attempt_pointer_invalid",
    });
  });

  it("keeps a settled owner unresolved when a later producer read becomes unavailable", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const first = await repository.claim(scope, request);
    const mixed = response("failed", null, "research", "complete");
    mixed.history[mixed.history.length - 1].producer_event_observation =
      "unavailable";
    mixed.producer_event_observation = "unavailable";

    const recovered = await observeCurrent(repository, mixed);
    expect(recovered.idempotencyKey).toBe(first.idempotencyKey);
    expect(recovered.producerEventIds).toEqual(["producer-event-a"]);
    expect((await repository.claim(scope, request)).idempotencyKey).toBe(
      first.idempotencyKey,
    );
  });

  it("releases only a producer-attested no-call refusal", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const first = await repository.claim(scope, request);
    const refused = await observeCurrent(
      repository,
      response("refused", null, "research", "no_call"),
    );
    expect(refused.idempotencyKey).toBeNull();
    expect(refused.producerEventIds).toEqual([]);
    expect((await repository.claim(scope, request)).idempotencyKey).not.toBe(
      first.idempotencyKey,
    );
  });

  it("keeps the key for a no-call state without its typed reason", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const first = await repository.claim(scope, request);
    const malformed = response("refused", null, "research", "no_call");
    malformed.history[1].producer_no_call_reason = null;
    await expect(observeCurrent(repository, malformed)).rejects.toMatchObject({
      code: "control_pre_admission_recovery_history_invalid",
    });
    expect((await repository.read(scope))?.idempotencyKey).toBe(
      first.idempotencyKey,
    );
  });

  it("retains the key when a reason appears without a no-call state", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const first = await repository.claim(scope, request);
    const malformed = response("failed", null, "research", "unavailable");
    malformed.history[1].producer_no_call_reason =
      "provider_preflight_not_started";
    await expect(observeCurrent(repository, malformed)).rejects.toMatchObject({
      code: "control_pre_admission_recovery_history_invalid",
    });
    expect((await repository.read(scope))?.idempotencyKey).toBe(
      first.idempotencyKey,
    );
  });

  it("retains the key when the aggregate no-call reason differs from history", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const first = await repository.claim(scope, request);
    const malformed = response("refused", null, "research", "no_call");
    Reflect.set(
      malformed,
      "producer_no_call_reason",
      "producer_run_binding_not_established",
    );
    await expect(observeCurrent(repository, malformed)).rejects.toMatchObject({
      code: "control_pre_admission_recovery_history_invalid",
    });
    expect((await repository.read(scope))?.idempotencyKey).toBe(
      first.idempotencyKey,
    );
  });

  it("rejects a reason outside the generated no-call union", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const first = await repository.claim(scope, request);
    const malformed = response("refused", null, "research", "no_call");
    Reflect.set(
      malformed.history[1],
      "producer_no_call_reason",
      "invented_reason",
    );
    await expect(observeCurrent(repository, malformed)).rejects.toMatchObject({
      code: "control_pre_admission_recovery_history_invalid",
    });
    expect((await repository.read(scope))?.idempotencyKey).toBe(
      first.idempotencyKey,
    );
  });

  it.each(["failed", "cancelled", "refused"] as const)(
    "retains the same key for terminal %s with unavailable producer observation",
    async (status) => {
      const repository =
        createControlPreAdmissionRecoveryRepository(memoryPort());
      const first = await repository.claim(scope, request);
      const unresolved = await observeCurrent(
        repository,
        response(status, null, "research", "unavailable"),
      );
      expect(unresolved.idempotencyKey).toBe(first.idempotencyKey);
      expect((await repository.claim(scope, request)).idempotencyKey).toBe(
        first.idempotencyKey,
      );
    },
  );

  it.each(["failed", "cancelled"] as const)(
    "rejects %s when it is mislabeled as a known no-call result",
    async (status) => {
      const repository =
        createControlPreAdmissionRecoveryRepository(memoryPort());
      const first = await repository.claim(scope, request);
      await expect(
        observeCurrent(
          repository,
          response(status, null, "research", "no_call"),
        ),
      ).rejects.toMatchObject({
        code: "control_pre_admission_recovery_history_invalid",
      });
      expect((await repository.read(scope))?.idempotencyKey).toBe(
        first.idempotencyKey,
      );
    },
  );

  it("does not release an intent for an untrusted no-call reason", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const first = await repository.claim(scope, request);
    const unsupportedReason = response("refused", null, "research", "no_call");
    unsupportedReason.history[1].failure_code = "preflight_failed";

    await expect(
      observeCurrent(repository, unsupportedReason),
    ).rejects.toMatchObject({
      code: "control_pre_admission_recovery_history_invalid",
    });
    expect((await repository.read(scope))?.idempotencyKey).toBe(
      first.idempotencyKey,
    );
  });

  it("accepts the default dev direct-admission path without fabricating provider settlement", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    await repository.claim(scope, request);
    const admitted = await observeCurrent(
      repository,
      response("admitted", "dev-job", "dev", "not_applicable"),
    );
    expect(admitted.idempotencyKey).toBeNull();
    expect(admitted.producerEventIds).toEqual([]);
  });

  it.each([
    [
      "principal",
      (value: ReturnType<typeof response>) => ({
        ...value,
        owner_binding: {
          ...value.owner_binding,
          actor_subject_sha256: "d".repeat(64),
        },
      }),
    ],
    [
      "tenant scope",
      (value: ReturnType<typeof response>) => ({
        ...value,
        owner_binding: { ...value.owner_binding, tenant_id: "tenant-other" },
      }),
    ],
    [
      "purpose",
      (value: ReturnType<typeof response>) => {
        const ownerBinding = { ...value.owner_binding };
        Reflect.set(ownerBinding, "purpose", "run.predictive_calibration.v1");
        return { ...value, owner_binding: ownerBinding };
      },
    ],
    [
      "body binding",
      (value: ReturnType<typeof response>) => ({
        ...value,
        owner_binding: { ...value.owner_binding, body_sha256: "e".repeat(64) },
      }),
    ],
  ] as const)(
    "refuses a mismatched %s owner binding without clearing the key",
    async (_name, mutate) => {
      const repository =
        createControlPreAdmissionRecoveryRepository(memoryPort());
      const first = await repository.claim(scope, request);
      await expect(
        observeCurrent(repository, mutate(response("refused"))),
      ).rejects.toMatchObject({
        code: "control_pre_admission_recovery_owner_binding_invalid",
      });
      expect((await repository.read(scope))?.idempotencyKey).toBe(
        first.idempotencyKey,
      );
    },
  );

  it("keeps the first observed run and job joined to the owner across recovery reads", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    await repository.claim(scope, request);
    await observeCurrent(repository, response("settled"));
    const changedRun = response("failed");
    changedRun.run_id = "run-other";
    changedRun.owner_binding.run_id = "run-other";
    await expect(observeCurrent(repository, changedRun)).rejects.toMatchObject({
      code: "control_pre_admission_recovery_run_conflict",
    });

    const devRepository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    await devRepository.claim(scope, { ...request, execution_profile: "dev" });
    await observeCurrent(
      devRepository,
      response("admitted", "job-first", "dev", "not_applicable"),
    );
    const changedJob = response(
      "admitted",
      "job-second",
      "dev",
      "not_applicable",
    );
    await expect(
      observeCurrent(devRepository, changedJob),
    ).rejects.toMatchObject({
      code: "control_pre_admission_recovery_job_conflict",
    });
  });

  it("rejects malformed supplied failure evidence instead of treating it as absent", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const first = await repository.claim(scope, request);
    const malformed = response("failed");
    malformed.history[1].failure_code = "invalid failure code";

    await expect(observeCurrent(repository, malformed)).rejects.toMatchObject({
      code: "control_pre_admission_recovery_history_invalid",
    });
    expect((await repository.read(scope))?.idempotencyKey).toBe(
      first.idempotencyKey,
    );
  });

  it("does not treat a complete observation without refs as empty evidence", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const first = await repository.claim(scope, request);
    const malformed = response("failed", null, "research", "complete");
    malformed.history[1].producer_event_ids = [];

    await expect(observeCurrent(repository, malformed)).rejects.toMatchObject({
      code: "control_pre_admission_recovery_history_invalid",
    });
    expect((await repository.read(scope))?.idempotencyKey).toBe(
      first.idempotencyKey,
    );
  });

  it("refuses a serious terminal complete event that skipped settlement", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const first = await repository.claim(scope, request);
    const malformed = response("failed", null, "research", "complete");
    malformed.history.splice(1, 1);
    malformed.history[1].sequence = 2;

    await expect(observeCurrent(repository, malformed)).rejects.toMatchObject({
      code: "control_pre_admission_recovery_history_invalid",
    });
    expect((await repository.read(scope))?.idempotencyKey).toBe(
      first.idempotencyKey,
    );
  });

  it("refuses a non-append-only mixed status history and keeps the key", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const first = await repository.claim(scope, request);
    const altered = response("failed", null, "research", "complete");
    altered.history[1] = { ...altered.history[1], sequence: 3 };
    await expect(observeCurrent(repository, altered)).rejects.toMatchObject({
      code: "control_pre_admission_recovery_history_invalid",
    });
    expect((await repository.read(scope))?.idempotencyKey).toBe(
      first.idempotencyKey,
    );
  });

  it("releases only an exact key/body after an explicit no-attempt response", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const first = await repository.claim(scope, request);
    expect(first.idempotencyKey).not.toBeNull();
    expect(
      await repository.releaseKnownNoAttempt(
        scope,
        request,
        first.idempotencyKey!,
        first.claimId,
      ),
    ).toBe(true);
    expect(await repository.read(scope)).toMatchObject({
      idempotencyKey: null,
      attemptId: null,
      status: null,
    });
    const next = await repository.claim(scope, request);
    expect(next.idempotencyKey).not.toBe(first.idempotencyKey);
  });

  it("retains an externally supplied key after a no-attempt response", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const externalKey = "caller-supplied-launch-key";
    const first = await repository.claim(scope, request, externalKey);

    expect(first.idempotencyKey).toBe(externalKey);
    expect(
      await repository.releaseKnownNoAttempt(
        scope,
        request,
        externalKey,
        first.claimId,
      ),
    ).toBe(false);
    expect((await repository.read(scope))?.idempotencyKey).toBe(externalKey);
  });

  it("normalizes historical unresolved records as non-releasable", async () => {
    const port = memoryPort();
    const repository = createControlPreAdmissionRecoveryRepository(port);
    const first = await repository.claim(scope, request);
    const record = await repository.read(scope);
    expect(record).not.toBeNull();
    const historical = { ...record! } as Record<string, unknown>;
    delete historical.intentSha256;
    delete historical.lastEventId;
    delete historical.noAttemptReleaseState;
    delete historical.launchGenerationId;
    port.records.set(record!.scopeKey, historical);

    const remounted = createControlPreAdmissionRecoveryRepository(port);
    const retry = await remounted.claim(scope, request);

    expect(retry.idempotencyKey).toBe(first.idempotencyKey);
    expect(retry.noAttemptReleaseState).toBe("retained");
    expect(
      await remounted.releaseKnownNoAttempt(
        scope,
        request,
        retry.idempotencyKey!,
        retry.claimId,
      ),
    ).toBe(false);
    expect((await remounted.read(scope))?.idempotencyKey).toBe(
      first.idempotencyKey,
    );
  });

  it("keeps an unresolved key when a retry receives a no-attempt response", async () => {
    const port = memoryPort();
    const original = createControlPreAdmissionRecoveryRepository(port);
    const first = await original.claim(scope, request);
    const reopened = createControlPreAdmissionRecoveryRepository(port);
    const retry = await reopened.claim(scope, request);

    expect(retry.idempotencyKey).toBe(first.idempotencyKey);
    expect(retry.claimId).not.toBe(first.claimId);
    expect(
      await reopened.releaseKnownNoAttempt(
        scope,
        request,
        retry.idempotencyKey!,
        retry.claimId,
      ),
    ).toBe(false);
    expect((await reopened.read(scope))?.idempotencyKey).toBe(
      first.idempotencyKey,
    );
    await expect(
      reopened.claim(scope, { ...request, nl_request: "Corrected policy" }),
    ).rejects.toMatchObject({
      code: "control_pre_admission_recovery_intent_unresolved",
    });
  });

  it("releases the shared key after both concurrent sends report no attempt", async () => {
    const port = memoryPort();
    const original = createControlPreAdmissionRecoveryRepository(port);
    const sibling = createControlPreAdmissionRecoveryRepository(port);
    const [one, two] = await Promise.all([
      original.claim(scope, request),
      sibling.claim(scope, request),
    ]);

    expect(one.idempotencyKey).toBe(two.idempotencyKey);
    expect(
      await original.releaseKnownNoAttempt(
        scope,
        request,
        one.idempotencyKey!,
        one.claimId,
      ),
    ).toBe(false);
    expect((await sibling.read(scope))?.idempotencyKey).toBe(
      one.idempotencyKey,
    );
    const corrected = { ...request, nl_request: "Corrected policy" };
    await expect(sibling.claim(scope, corrected)).rejects.toMatchObject({
      code: "control_pre_admission_recovery_intent_unresolved",
    });
    expect(
      await original.releaseKnownNoAttempt(
        scope,
        request,
        one.idempotencyKey!,
        one.claimId,
      ),
    ).toBe(false);
    expect(
      await sibling.releaseKnownNoAttempt(
        scope,
        request,
        two.idempotencyKey!,
        two.claimId,
      ),
    ).toBe(true);
    const next = await sibling.claim(scope, corrected);
    expect(next.idempotencyKey).not.toBe(one.idempotencyKey);
    expect(
      await original.releaseKnownNoAttempt(
        scope,
        corrected,
        next.idempotencyKey!,
        one.claimId,
      ),
    ).toBe(false);
    expect((await sibling.read(scope))?.idempotencyKey).toBe(
      next.idempotencyKey,
    );
  });

  it("retains an internally generated key after an explicit manual retry", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const first = await repository.claim(scope, request);
    const key = first.idempotencyKey!;
    const explicit = await repository.claim(scope, request, key);

    expect(explicit.noAttemptReleaseState).toBe("retained");
    for (const claim of [first, explicit]) {
      expect(
        await repository.releaseKnownNoAttempt(
          scope,
          request,
          key,
          claim.claimId,
        ),
      ).toBe(false);
    }
    expect((await repository.read(scope))?.idempotencyKey).toBe(key);
  });

  it("preserves old first-claim rows that lack a per-send identifier", async () => {
    const port = memoryPort();
    const repository = createControlPreAdmissionRecoveryRepository(port);
    const first = await repository.claim(scope, request);
    const record = (await repository.read(scope))!;
    const historical: Record<string, unknown> = {
      ...record,
      noAttemptReleaseState: "first_internal_claim",
    };
    delete historical.launchGenerationId;
    port.records.set(record.scopeKey, historical);

    const retry = await repository.claim(scope, request);
    expect(retry.idempotencyKey).toBe(first.idempotencyKey);
    expect(retry.noAttemptReleaseState).toBe("retained");
    expect(
      await repository.releaseKnownNoAttempt(
        scope,
        request,
        retry.idempotencyKey!,
        retry.claimId,
      ),
    ).toBe(false);
  });

  it("retains an attempt key when the body differs or the server attempt is known", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const first = await repository.claim(scope, request);
    expect(
      await repository.releaseKnownNoAttempt(
        scope,
        { ...request, nl_request: "different" },
        first.idempotencyKey!,
        first.claimId,
      ),
    ).toBe(false);
    await repository.rememberAttemptId(scope, "a".repeat(32), first);
    expect(
      await repository.releaseKnownNoAttempt(
        scope,
        request,
        first.idempotencyKey!,
        first.claimId,
      ),
    ).toBe(false);
    expect((await repository.read(scope))?.idempotencyKey).toBe(
      first.idempotencyKey,
    );
  });

  it.each([undefined, "same-manual-key"])(
    "does not bind a delayed lookup or launch acknowledgement to a replacement generation (%s)",
    async (manualKey) => {
      const repository =
        createControlPreAdmissionRecoveryRepository(memoryPort());
      const first = await repository.claim(scope, request, manualKey);
      const pending = (await repository.read(scope))!;
      const terminal = response("admitted", "job-a", "dev", "not_applicable");
      expect(await repository.observe(scope, terminal, pending)).toMatchObject({
        attemptId: terminal.attempt_id,
        idempotencyKey: null,
      });

      const nextBody = manualKey
        ? request
        : {
            ...request,
            nl_request: "A later launch",
          };
      const next = await repository.claim(scope, nextBody, manualKey);
      expect(next.launchGenerationId).not.toBe(first.launchGenerationId);
      expect(next.idempotencyKey === first.idempotencyKey).toBe(
        manualKey !== undefined,
      );

      expect(await repository.observe(scope, terminal, pending)).toBeNull();
      expect(
        await repository.rememberAttemptId(scope, terminal.attempt_id, first),
      ).toBeNull();
      expect(await repository.read(scope)).toMatchObject({
        idempotencyKey: next.idempotencyKey,
        launchGenerationId: next.launchGenerationId,
        attemptId: null,
        status: null,
      });
    },
  );

  it("continues to read the same verified attempt on a row without a generation field", async () => {
    const port = memoryPort();
    const repository = createControlPreAdmissionRecoveryRepository(port);
    await repository.claim(scope, request);
    const current = (await repository.read(scope))!;
    const historical: Record<string, unknown> = { ...current };
    delete historical.launchGenerationId;
    port.records.set(current.scopeKey, historical);

    const observed = (await repository.read(scope))!;
    expect(observed.launchGenerationId).toBeNull();
    const terminal = response("admitted", "job-a", "dev", "not_applicable");
    expect(await repository.observe(scope, terminal, observed)).toMatchObject({
      attemptId: terminal.attempt_id,
      idempotencyKey: null,
    });
    const accepted = (await repository.read(scope))!;
    expect(await repository.observe(scope, terminal, accepted)).toMatchObject({
      attemptId: terminal.attempt_id,
      launchGenerationId: null,
    });
    expect(await repository.observe(scope, terminal, observed)).toMatchObject({
      attemptId: terminal.attempt_id,
      idempotencyKey: null,
    });
  });

  it("does not attach an attempt to a cleared record with no observed key or attempt", async () => {
    const repository =
      createControlPreAdmissionRecoveryRepository(memoryPort());
    const claimed = await repository.claim(scope, request);
    expect(
      await repository.releaseKnownNoAttempt(
        scope,
        request,
        claimed.idempotencyKey!,
        claimed.claimId,
      ),
    ).toBe(true);
    const cleared = (await repository.read(scope))!;
    const terminal = response("admitted", "job-a", "dev", "not_applicable");
    expect(await repository.observe(scope, terminal, cleared)).toBeNull();
    expect(
      await repository.rememberAttemptId(scope, terminal.attempt_id, cleared),
    ).toBeNull();
    expect((await repository.read(scope))?.attemptId).toBeNull();
  });

  it("does not mint a replacement key for a legacy terminal row without owner proof", async () => {
    const port = memoryPort();
    const repository = createControlPreAdmissionRecoveryRepository(port);
    const first = await repository.claim(scope, request);
    await repository.rememberAttemptId(scope, "a".repeat(32), first);
    const record = await repository.read(scope);
    expect(record).not.toBeNull();
    const legacy = { ...record! } as Record<string, unknown>;
    delete legacy.intentSha256;
    delete legacy.lastEventId;
    delete legacy.noAttemptReleaseState;
    delete legacy.launchGenerationId;
    legacy.idempotencyKey = null;
    port.records.set(record!.scopeKey, legacy);

    const remounted = createControlPreAdmissionRecoveryRepository(port);
    await expect(remounted.claim(scope, request)).rejects.toMatchObject({
      code: "control_pre_admission_recovery_legacy_attempt_unverified",
    });
    expect(first.idempotencyKey).not.toBeNull();
    expect((await remounted.read(scope))?.idempotencyKey).toBeNull();
  });

  it("fails closed on malformed persisted state instead of treating it as absent", async () => {
    const port = memoryPort();
    const repository = createControlPreAdmissionRecoveryRepository(port);
    const initial = await repository.claim(scope, request);
    const record = await repository.read(scope);
    expect(record).not.toBeNull();
    port.records.set(record!.scopeKey, { ...record, unexpected: "present" });

    await expect(repository.claim(scope, request)).rejects.toBeInstanceOf(
      ControlPreAdmissionRecoveryError,
    );
    expect(initial.idempotencyKey).toBeTruthy();
  });
});
