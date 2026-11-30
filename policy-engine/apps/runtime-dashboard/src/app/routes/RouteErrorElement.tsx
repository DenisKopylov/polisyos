import { isRouteErrorResponse, useRouteError } from "react-router-dom";

import { isRuntimeApiRequestError } from "@/api/http";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { Card, EmptyState } from "@polisyos/atlas-ui";

function getRequestStatus(error: unknown) {
  if (isRouteErrorResponse(error)) {
    return error.status;
  }
  if (isRuntimeApiRequestError(error)) {
    return error.status;
  }
  return null;
}

function getErrorMessage(error: unknown) {
  if (isRouteErrorResponse(error)) {
    return `${error.status} ${error.statusText || "Route error"}`;
  }
  if (error instanceof Error) {
    return error.message;
  }
  return "Unknown route error";
}

export function RouteErrorElement() {
  const error = useRouteError();
  const { t } = useI18n();
  const status = getRequestStatus(error);
  const requestFailure = status === 0 || status === 401 || status === 403;
  const title = requestFailure
    ? t("common.unavailable")
    : t("common.pageErrorTitle");
  const body =
    status === 401
      ? t("shell.header.workspaceSessionRequired")
      : status === 403
        ? t("common.accessDenied")
        : status === 0
          ? t("common.pageErrorBody")
          : `${t("common.pageErrorBody")} ${getErrorMessage(error)}`;

  return (
    <div
      className="workspace-frame workspace-frame--full-width"
      role={requestFailure ? "alert" : undefined}
    >
      <Card>
        <EmptyState title={title} body={body} />
      </Card>
    </div>
  );
}
