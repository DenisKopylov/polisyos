import { useCallback } from "react";

import {
  sameProblemFramingSelectionPointer,
  useProblemFraming,
  type ProblemFramingReadback,
  type ProblemFramingSelectionPointer,
} from "@/features/problemFraming";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { useChatStore } from "../state/useChatStore";

/** Preserve Clerk conversation history while sharing the server framing flow. */
export function useClerkProblemFraming() {
  const { t } = useI18n();
  const conversationGeneration = useChatStore(
    (store) => store.conversationGeneration,
  );
  const recordSelection = useCallback(
    (
      pointer: ProblemFramingSelectionPointer,
      readback: ProblemFramingReadback,
    ) => {
      const store = useChatStore.getState();
      const alreadyRecorded = store.messages.some(
        (message) =>
          message.framingSelection &&
          sameProblemFramingSelectionPointer(message.framingSelection, pointer),
      );
      if (alreadyRecorded) return;

      const selectionText = [
        t("clerk.framing.selectionRecorded"),
        `${t("clerk.framing.caseId")}: ${pointer.caseId}`,
        `${t("clerk.framing.revision")}: ${readback.revision.revision_number}`,
        `${t("clerk.framing.frame")}: ${pointer.frameId}`,
        `${t("clerk.framing.scopeRef")}: ${pointer.frameScopeRef}`,
        t("clerk.framing.candidateAndCost"),
      ].join("\n");
      store.addSystemMessage({
        id: `framing_selection_${Date.now()}_${pointer.frameId}`,
        content: selectionText,
        framingSelection: pointer,
        timestamp: Date.now(),
      });
    },
    [t],
  );

  return useProblemFraming({
    onSelectionAccepted: recordSelection,
    resetKey: conversationGeneration,
  });
}
