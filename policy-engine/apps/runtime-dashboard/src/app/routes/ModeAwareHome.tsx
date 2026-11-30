import { lazy, Suspense, useEffect } from "react";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";

import { useFeatureFlags } from "@/app/providers/FeatureFlagProvider";
import { useInterfaceMode } from "@/app/providers/InterfaceModeProvider";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { PageSkeleton } from "@polisyos/atlas-ui";

const DashboardPage = lazy(() =>
  import("@/features/dashboard/routes.public").then((module) => ({
    default: module.DashboardPage,
  })),
);
const ClerkChatPage = lazy(() =>
  import("@/features/clerk/routes.public").then((module) => ({
    default: module.ClerkChatPage,
  })),
);

export function ModeAwareHome() {
  const { isClerk, setMode } = useInterfaceMode();
  const { flags, status } = useFeatureFlags();
  const { t } = useI18n();
  const [searchParams] = useSearchParams();
  const location = useLocation();
  const navigate = useNavigate();
  const requestedModes = searchParams.getAll("mode");
  const requestsClerk =
    requestedModes.length === 1 && requestedModes[0] === "clerk";
  const flagsLoading = status.label === "loading";
  const clerkEntryAllowed = status.label === "ready" && flags.enableClerkMode;

  useEffect(() => {
    if (!requestsClerk || !clerkEntryAllowed) {
      return;
    }
    setMode("clerk");
    const remaining = new URLSearchParams(searchParams);
    remaining.delete("mode");
    void navigate(
      {
        pathname: location.pathname,
        search: remaining.toString(),
        hash: location.hash,
      },
      { replace: true, state: location.state, preventScrollReset: true },
    );
  }, [
    clerkEntryAllowed,
    location.hash,
    location.pathname,
    location.state,
    navigate,
    requestsClerk,
    searchParams,
    setMode,
  ]);

  if (requestsClerk && (flagsLoading || (clerkEntryAllowed && !isClerk))) {
    return <PageSkeleton />;
  }

  return (
    <Suspense fallback={<PageSkeleton />}>
      {requestsClerk && !isClerk && !clerkEntryAllowed ? (
        <p role="status" className="text-muted-foreground text-sm">
          {t("mode.clerk")} · {t("common.unavailable")}
        </p>
      ) : null}
      {isClerk ? <ClerkChatPage /> : <DashboardPage />}
    </Suspense>
  );
}
