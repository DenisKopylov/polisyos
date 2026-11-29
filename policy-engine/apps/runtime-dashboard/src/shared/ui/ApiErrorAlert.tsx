import { Text, type AsyncSectionErrorPresentation } from "@polisyos/atlas-ui";

import { isRuntimeApiRequestError, RuntimeApiRequestError } from "@/api/http";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { useMaybeNetworkStatus } from "@/shared/network";

type RequestProblemKind =
  | "offline"
  | "access"
  | "missing"
  | "conflict"
  | "validation"
  | "server"
  | "unknown";

function requestProblemKind(
  error: unknown,
  online: boolean | undefined,
): RequestProblemKind {
  if (isRuntimeApiRequestError(error)) {
    if (error.status === 0) return "offline";
    if (error.status === 401 || error.status === 403) return "access";
    if (error.status === 404) return "missing";
    if (error.status === 409) return "conflict";
    if (error.status === 400 || error.status === 422) return "validation";
    if (error.status >= 500) return "server";
    return "unknown";
  }
  return online === false ? "offline" : "unknown";
}

type ApiErrorAlertProps = {
  error: unknown;
  title?: string;
  mutationOutcome?: "unconfirmed";
};

export function ApiErrorAlert({
  error,
  title,
  mutationOutcome,
}: ApiErrorAlertProps) {
  const { t } = useI18n();
  const network = useMaybeNetworkStatus();
  const resolvedTitle =
    title ??
    t(
      mutationOutcome === "unconfirmed"
        ? "shared.ui.apiErrorAlert.mutationOutcomeTitle"
        : "common.requestFailed",
    );
  const kind = requestProblemKind(error, network?.online);
  const technicalDetail =
    error instanceof RuntimeApiRequestError
      ? error.detail
      : error instanceof Error
        ? error.message
        : String(error);

  return (
    <div className="atlas-error text-danger">
      <Text as="p" typography={false} className="font-semibold">
        {resolvedTitle}
      </Text>
      <Text as="p" typography={false} className="mt-1">
        {t(`shared.ui.apiErrorAlert.${kind}.summary`)}
      </Text>
      <Text as="p" typography={false} className="mt-1">
        {t(`shared.ui.apiErrorAlert.${kind}.next`)}
      </Text>
      {mutationOutcome === "unconfirmed" ? (
        <Text as="p" typography={false} className="mt-1">
          {t("shared.ui.apiErrorAlert.mutationUncertain")}
        </Text>
      ) : null}
      <details
        className="mt-2 text-xs"
        data-testid="api-error-technical-details"
      >
        <summary>{t("shared.ui.apiErrorAlert.technicalDetails")}</summary>
        <Text as="p" typography={false} className="mt-1 break-words">
          {technicalDetail}
        </Text>
        {error instanceof RuntimeApiRequestError ? (
          <Text as="p" typography={false} className="mt-1 font-mono">
            <span>
              {t("shared.ui.apiErrorAlert.status", { status: error.status })}
            </span>{" "}
            <span>
              {t("shared.ui.apiErrorAlert.code", { code: error.code })}
            </span>
            {error.requestId ? (
              <>
                {" "}
                <span>
                  {t("shared.ui.apiErrorAlert.requestId", {
                    requestId: error.requestId,
                  })}
                </span>
              </>
            ) : null}
          </Text>
        ) : null}
      </details>
    </div>
  );
}

export function renderApiErrorAlert({
  error,
  title,
}: AsyncSectionErrorPresentation) {
  return <ApiErrorAlert error={error} title={title} />;
}
