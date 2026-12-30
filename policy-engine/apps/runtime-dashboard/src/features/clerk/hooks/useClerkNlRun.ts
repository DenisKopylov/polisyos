import { useCallback, useLayoutEffect, useRef, useState } from "react";

import { useLaunchNlRun } from "@/api/hooks/useLaunchNlRun";
import { useLlmProfiles } from "@/api/hooks/useLlmProfiles";
import { useAuthz } from "@/app/authz/AuthzProvider";
import { getSseRealtimeTransport } from "@/app/realtime/sseTransport";
import type { RealtimeSubscription } from "@/app/realtime/types";
import {
  buildNaturalLanguageLaunchRequest,
  modelProfileRecipientEndpoint,
  resolveLaunchProfiles,
  type NaturalLanguageLaunchFormValues,
} from "@/features/composer";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { bindProblemFramingSelection } from "@/features/problemFraming";
import { buildClerkFormDefaults } from "../domain/clerkDefaults";
import {
  hasProducerFinishedAt,
  useChatStore,
  type FramingSelectionPointer,
} from "../state/useChatStore";

type RunActivity = {
  conversationGeneration: number;
  subscription: RealtimeSubscription | null;
};

export function useClerkNlRun() {
  const { locale, t } = useI18n();
  const authz = useAuthz();
  const recoveryScope =
    authz.status === "ready" &&
    authz.user?.tenant_id &&
    authz.user.cell_id &&
    authz.user.user_id
      ? {
          tenantId: authz.user.tenant_id,
          cellId: authz.user.cell_id,
          userId: authz.user.user_id,
        }
      : null;
  const launchMutation = useLaunchNlRun(recoveryScope);
  const profilesQuery = useLlmProfiles();
  const profiles = profilesQuery.data?.profiles ?? [];
  const isStreaming = useChatStore((state) => state.isStreaming);
  const conversationGeneration = useChatStore(
    (state) => state.conversationGeneration,
  );
  const [recipient, setRecipient] = useState<{
    id: string;
    binding: string;
  } | null>(null);
  function resolveRecipient(id: string | null) {
    if (!id || !recoveryScope || profilesQuery.isError) return null;
    const profile = resolveLaunchProfiles([id], profiles, false)?.[0];
    if (!profile) return null;
    const binding = JSON.stringify([
      recoveryScope,
      conversationGeneration,
      id,
      profile.provider,
      profile.model_id,
      modelProfileRecipientEndpoint(profile),
      profile.input_cost_per_mtoken_usd,
      profile.output_cost_per_mtoken_usd,
    ]);
    return { profile, binding };
  }
  const current = resolveRecipient(recipient?.id ?? null);
  const selectedProfile =
    current && current.binding === recipient?.binding ? current.profile : null;
  const setSelectedProfileId = (id: string | null) => {
    const next = resolveRecipient(id);
    setRecipient(
      next ? { id: next.profile.profile_id, binding: next.binding } : null,
    );
  };
  // Returning to the original price, route or principal cannot revive a stale choice.
  useLayoutEffect(() => {
    if (recipient && !selectedProfile) setRecipient(null);
  }, [recipient, selectedProfile]);
  const activityRef = useRef<RunActivity | null>(null);
  const mountedRef = useRef(false);

  const closeCurrentActivity = useCallback(() => {
    const activity = activityRef.current;
    activityRef.current = null;
    activity?.subscription?.close();
  }, []);

  const stopTracking = useCallback(() => {
    const store = useChatStore.getState();
    if (
      !store.streamInterruption ||
      !store.currentRunId ||
      activityRef.current?.conversationGeneration !==
        store.conversationGeneration
    ) {
      return;
    }
    closeCurrentActivity();
    store.setStreaming(false);
  }, [closeCurrentActivity]);

  useLayoutEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      closeCurrentActivity();
    };
  }, [closeCurrentActivity]);

  useLayoutEffect(() => {
    const activity = activityRef.current;
    if (
      activity &&
      activity.conversationGeneration !== conversationGeneration
    ) {
      closeCurrentActivity();
    }
  }, [closeCurrentActivity, conversationGeneration]);

  const submit = useCallback(
    async (
      question: string,
      domainHint?: string,
      framingSelection?: FramingSelectionPointer,
    ): Promise<boolean> => {
      const store = useChatStore.getState();
      if (!mountedRef.current || store.isStreaming) return false;
      if (!selectedProfile) {
        store.addSystemMessage({
          id: `sys_profile_required_${Date.now()}`,
          content: t("clerk.modelProfileRequired"),
          timestamp: Date.now(),
        });
        return false;
      }
      closeCurrentActivity();
      const activity: RunActivity = {
        conversationGeneration: store.conversationGeneration,
        subscription: null,
      };
      activityRef.current = activity;
      const isCurrentActivity = () =>
        activityRef.current === activity &&
        useChatStore.getState().conversationGeneration ===
          activity.conversationGeneration;

      store.setStreaming(true);
      const userMsgId = store.addUserMessage(question, framingSelection);
      const systemMsgId = `sys_${userMsgId}`;
      store.addSystemMessage({
        id: systemMsgId,
        content: "",
        timestamp: Date.now(),
      });

      try {
        const defaults = buildClerkFormDefaults(selectedProfile.profile_id);
        const formValues: NaturalLanguageLaunchFormValues = {
          ...defaults,
          nlRequest: question,
          domainHint: domainHint || "",
        };

        const body = buildNaturalLanguageLaunchRequest(formValues, {
          locale,
          llmProfiles: profiles,
          preflightEnabled: true,
          autoMaterializationEnabled: true,
          maxParallelConstraint: 1,
          maxIterationsConstraint: 10,
        });
        const launchBody = framingSelection
          ? bindProblemFramingSelection(body, framingSelection)
          : body;
        const result = await launchMutation.mutateAsync(launchBody);
        if (!isCurrentActivity()) return false;

        if (result.status !== "accepted" || !result.run_id) {
          closeCurrentActivity();
          store.updateSystemMessage(systemMsgId, {
            content: result.message ?? "Launch rejected",
            controlJobId: result.job_id,
            error: result.message,
          });
          store.setStreaming(false);
          return false;
        }

        const runId = result.run_id;
        const isCurrentRun = () =>
          isCurrentActivity() && useChatStore.getState().currentRunId === runId;
        let lastSnapshotAt = Number.NEGATIVE_INFINITY;
        store.setCurrentRunId(runId);
        store.updateSystemMessage(systemMsgId, {
          runId,
          content: "",
        });

        const transport = getSseRealtimeTransport();
        const subscription = transport.subscribe(
          { channel: "runs.byId", runId },
          {
            onMessage: (event) => {
              if (!isCurrentRun()) return;
              try {
                const payload = JSON.parse(event.data) as {
                  run_id?: unknown;
                  cursor?: unknown;
                  status?: unknown;
                  finished_at?: string | null;
                } | null;
                if (
                  payload?.run_id !== runId ||
                  typeof payload.cursor !== "string" ||
                  typeof payload.status !== "string" ||
                  !payload.status.trim()
                ) {
                  return;
                }
                const observedAt = Date.parse(payload.cursor);
                if (
                  !Number.isFinite(observedAt) ||
                  observedAt < lastSnapshotAt
                ) {
                  return;
                }
                lastSnapshotAt = observedAt;
                const runStatus = payload.status;
                if (hasProducerFinishedAt(payload.finished_at)) {
                  store.updateSystemMessage(systemMsgId, {
                    runStatus,
                    runFinishedAt: payload.finished_at,
                  });
                  closeCurrentActivity();
                  store.setStreaming(false);
                } else {
                  store.updateSystemMessage(systemMsgId, { runStatus });
                  if (useChatStore.getState().streamInterruption) {
                    store.setStreamInterruption(null);
                  }
                }
              } catch {
                // ignore parse errors
              }
            },
            onError: () => {
              if (isCurrentRun()) store.setStreamInterruption("disconnected");
            },
            onOpen: () => {
              if (
                isCurrentRun() &&
                useChatStore.getState().streamInterruption === "disconnected"
              ) {
                store.setStreamInterruption("awaiting_snapshot");
              }
            },
          },
        );
        if (isCurrentActivity()) {
          activity.subscription = subscription;
        } else {
          subscription.close();
        }
        return true;
      } catch (err) {
        if (!isCurrentActivity()) return false;
        if (useChatStore.getState().currentRunId !== null) {
          store.setStreamInterruption("disconnected");
          return true;
        }
        closeCurrentActivity();
        store.updateSystemMessage(systemMsgId, {
          content:
            err instanceof Error ? err.message : "Failed to launch analysis",
          error: err instanceof Error ? err.message : "Unknown error",
        });
        store.setStreaming(false);
        return false;
      }
    },
    [
      closeCurrentActivity,
      launchMutation,
      locale,
      profiles,
      selectedProfile,
      t,
    ],
  );

  return {
    submit,
    stopTracking,
    isLoading: isStreaming,
    recovery: launchMutation.recovery,
    profiles,
    profilesLoading: profilesQuery.isLoading,
    selectedProfile,
    selectedProfileId: selectedProfile?.profile_id ?? null,
    setSelectedProfileId,
  };
}
