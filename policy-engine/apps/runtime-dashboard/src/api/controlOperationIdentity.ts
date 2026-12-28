import {
  captureAuthSessionGuard,
  readAuthSessionGeneration,
  readAuthSessionState,
} from "@/app/auth/authSession";
import { useMaybeAuthz } from "@/app/authz/AuthzProvider";

import {
  canonicalControlJson,
  requireControlScope,
  controlDigest,
} from "./controlPreAdmissionRecovery";

const OPERATION_KEY_PREFIX = "polisyos:control-operation-identity:v2";

type StoredOperationIdentity = Readonly<{
  schema: "polisyos.control-operation-identity.v2";
  operationId: string;
  requestDigest: string;
  idempotencyKey: string;
}>;

export type ControlOperationIdentity = Readonly<{
  operationId: string;
  requestDigest: string;
  idempotencyKey: string;
  storageKey: string;
}>;

const pendingClaims = new WeakMap<
  Storage,
  Map<string, Promise<ControlOperationIdentity>>
>();

function getSessionStorage(storage?: Storage): Storage {
  if (storage) return storage;
  try {
    if (typeof window === "undefined") {
      throw new Error("control_operation_storage_unavailable");
    }
    return window.sessionStorage;
  } catch {
    throw new Error("control_operation_storage_unavailable");
  }
}

function parseStoredIdentity(
  raw: string,
  operationId: string,
  requestDigest: string,
): StoredOperationIdentity {
  let value: unknown;
  try {
    value = JSON.parse(raw);
  } catch {
    throw new Error("control_operation_identity_corrupt");
  }
  if (
    typeof value !== "object" ||
    value === null ||
    Array.isArray(value) ||
    !Object.hasOwn(value, "schema") ||
    !Object.hasOwn(value, "operationId") ||
    !Object.hasOwn(value, "requestDigest") ||
    !Object.hasOwn(value, "idempotencyKey")
  ) {
    throw new Error("control_operation_identity_corrupt");
  }
  const record = value as Record<string, unknown>;
  if (
    record.schema !== "polisyos.control-operation-identity.v2" ||
    record.operationId !== operationId ||
    record.requestDigest !== requestDigest ||
    typeof record.idempotencyKey !== "string" ||
    Object.keys(record).length !== 4 ||
    !/^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/iu.test(
      record.idempotencyKey,
    )
  ) {
    throw new Error("control_operation_identity_corrupt");
  }
  return record as StoredOperationIdentity;
}

/**
 * Reuse a persisted key for one exact unresolved request, creating it before
 * the first network dispatch. A different request gets a distinct key.
 */
async function claimControlOperationIdentity(
  operationId: string,
  canonical: string,
  wire: string,
  scope: ReturnType<typeof requireControlScope>,
  storage?: Storage,
  cryptoProvider: Crypto = globalThis.crypto,
): Promise<ControlOperationIdentity> {
  const store = getSessionStorage(storage);
  const scopeJson = canonicalControlJson(scope);
  if (scopeJson === undefined)
    throw new Error("control_operation_scope_invalid");
  const encoded = operationId + "\n" + canonical;
  const [requestDigest, ...legacyDigests] = await Promise.all([
    controlDigest(scopeJson + "\n" + encoded, cryptoProvider),
    ...Array.from(new Set([canonical, wire]), (body) =>
      controlDigest(operationId + "\n" + body, cryptoProvider),
    ),
  ]);
  const legacyPrefix =
    "polisyos:control-operation-identity:v1:" +
    encodeURIComponent(operationId) +
    ":";
  const storageKey = `${OPERATION_KEY_PREFIX}:${encodeURIComponent(operationId)}:${requestDigest}`;
  let claims = pendingClaims.get(store);
  if (!claims) {
    claims = new Map();
    pendingClaims.set(store, claims);
  }
  const existingClaim = claims.get(storageKey);
  if (existingClaim) return existingClaim;

  const claim = Promise.resolve().then(() => {
    function readKey(key: string) {
      try {
        return store.getItem(key);
      } catch {
        throw new Error("control_operation_storage_unavailable");
      }
    }
    // A pending legacy operation has no actor proof. Never silently replace
    // an ambiguous intent with a new Idempotency-Key on upgrade.
    if (
      legacyDigests.some((digest) => readKey(legacyPrefix + digest) !== null)
    ) {
      throw new Error("control_operation_legacy_reconciliation_required");
    }
    const raw = readKey(storageKey);
    if (raw !== null) {
      const stored = parseStoredIdentity(raw, operationId, requestDigest);
      return { ...stored, storageKey };
    }
    if (typeof cryptoProvider?.randomUUID !== "function") {
      throw new Error("control_operation_identity_unavailable");
    }
    const stored: StoredOperationIdentity = {
      schema: "polisyos.control-operation-identity.v2",
      operationId,
      requestDigest,
      idempotencyKey: cryptoProvider.randomUUID(),
    };
    try {
      store.setItem(storageKey, JSON.stringify(stored));
    } catch {
      throw new Error("control_operation_storage_unavailable");
    }
    return { ...stored, storageKey };
  });
  claims.set(storageKey, claim);
  try {
    return await claim;
  } finally {
    if (claims.get(storageKey) === claim) claims.delete(storageKey);
  }
}

/** Clear a key only after the matching operation returned a terminal response. */
function completeControlOperationIdentity(
  identity: ControlOperationIdentity,
  storage?: Storage,
): void {
  const store = getSessionStorage(storage);
  let raw: string | null;
  try {
    raw = store.getItem(identity.storageKey);
  } catch {
    throw new Error("control_operation_storage_unavailable");
  }
  if (raw === null) return;
  const stored = parseStoredIdentity(
    raw,
    identity.operationId,
    identity.requestDigest,
  );
  if (stored.idempotencyKey === identity.idempotencyKey) {
    try {
      store.removeItem(identity.storageKey);
    } catch {
      throw new Error("control_operation_storage_unavailable");
    }
  }
}

/** Select a stable, issuer-bound retry owner from the current verified session. */
export function useVerifiedControlScope() {
  const authz = useMaybeAuthz();
  const user =
    authz?.status === "ready" && authz.decision.kind === "verified"
      ? authz.user
      : undefined;
  if (
    !user?.cell_id ||
    !user.control_actor_ref ||
    !/^sha256:[0-9a-f]{64}$/u.test(user.control_actor_ref) ||
    authz?.sessionGeneration !== readAuthSessionGeneration() ||
    readAuthSessionState().status === "expired" ||
    (user.principal_type !== "user" && user.principal_type !== "service")
  )
    return null;
  return {
    tenantId: user.tenant_id,
    userId: user.user_id,
    cellId: user.cell_id,
    controlActorRef: user.control_actor_ref,
  };
}

/** Bind each attempt to the verified identity that observed the current session. */
export function useControlOperation() {
  const owner = useVerifiedControlScope();
  const generation = readAuthSessionGeneration();
  return async function dispatch<Body, Result>(
    operationId: string,
    body: Body,
    send: (payload: Body, key: string) => Promise<Result>,
  ): Promise<Result> {
    if (
      !owner ||
      generation !== readAuthSessionGeneration() ||
      readAuthSessionState().status === "expired"
    ) {
      throw new Error("control_operation_scope_not_established");
    }
    const requireCurrent = captureAuthSessionGuard();
    const scope = requireControlScope(owner);
    const canonical = canonicalControlJson(body);
    if (canonical === undefined)
      throw new Error("control_operation_request_invalid");
    const identity = await claimControlOperationIdentity(
      operationId,
      canonical,
      JSON.stringify(body),
      scope,
    );
    requireCurrent();
    try {
      // Send exactly what was hashed even if the caller mutated the original
      // object while the asynchronous digest was being computed.
      const result = await send(JSON.parse(canonical), identity.idempotencyKey);
      requireCurrent();
      completeControlOperationIdentity(identity);
      return result;
    } finally {
      requireCurrent();
    }
  };
}
