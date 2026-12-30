import { useId, type ReactNode } from "react";

import type { AuthMePayload } from "@/api/validators";
import {
  belongsToCurrentBoundary,
  hasValue,
  isExactCurrentGrant,
} from "@/app/authz/organizationActions";
import { useMaybeAuthz } from "@/app/authz/AuthzProvider";
import { useI18n } from "@/shared/i18n/LocaleProvider";
import { formatDate } from "@/shared/lib/utils";
import {
  Badge,
  type BadgeTone,
  Button,
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@polisyos/atlas-ui";

type OrganizationAuthority = NonNullable<
  AuthMePayload["organization_authority"]
>;
type OrganizationAppointment = OrganizationAuthority["appointments"][number];
type OrganizationAction = OrganizationAppointment["actions"][number];

const REASON_TRANSLATIONS: Readonly<Record<string, string>> = {
  appointment_verified: "verified",
  appointment_exact_scope_or_delegation_not_established: "exactScope",
  appointment_legacy_version_unverifiable: "legacy",
  organization_appointment_verified: "verified",
  organization_appointment_expired: "expired",
  organization_appointment_not_current: "notCurrent",
  organization_appointment_revoked: "revoked",
  organization_appointment_exact_resource_required: "exactResource",
  organization_appointment_review_required: "review",
  organization_appointment_conflict: "conflict",
  organization_appointment_denied: "denied",
};

function actionDisplayState(
  appointment: OrganizationAppointment,
  action: OrganizationAction,
  exactGrant: boolean,
): OrganizationAction["status"] | null {
  if (appointment.status === "revoked" || action.status === "revoked") {
    return "revoked";
  }
  if (
    appointment.status === "review_required" ||
    action.status === "review_required"
  ) {
    return "review_required";
  }
  if (action.status === "contested") {
    return "contested";
  }
  if (action.status === "denied" || action.effect === "deny") {
    return "denied";
  }
  return exactGrant ? action.status : null;
}

function statusTone(
  state:
    | OrganizationAction["status"]
    | OrganizationAppointment["status"]
    | null,
): BadgeTone {
  if (state === "allowed" || state === "verified") {
    return "ok";
  }
  if (state === "revoked" || state === "denied") {
    return "fail";
  }
  if (state === "review_required" || state === "contested") {
    return "warn";
  }
  return "neutral";
}

function reasonTranslation(reason: string): string {
  return Object.hasOwn(REASON_TRANSLATIONS, reason)
    ? (REASON_TRANSLATIONS[reason] ?? "unknown")
    : "unknown";
}

function Detail({
  label,
  children,
}: Readonly<{
  label: string;
  children: ReactNode;
}>) {
  return (
    <div className="min-w-0">
      <dt className="text-muted text-xs">{label}</dt>
      <dd className="text-sm break-words">{children}</dd>
    </div>
  );
}

export default function MyAccess() {
  const authz = useMaybeAuthz();
  const { locale, t } = useI18n();
  const headingId = useId();

  if (
    !authz ||
    authz.status !== "ready" ||
    authz.decision.kind !== "verified" ||
    authz.user?.principal_type !== "user"
  ) {
    return null;
  }

  const user = authz.user;
  const authority = user.organization_authority ?? null;
  const appointments =
    authority?.appointments.filter((appointment) =>
      belongsToCurrentBoundary(appointment, user),
    ) ?? [];
  const date = (value: string) => (
    <time dateTime={value}>
      {formatDate(value, locale, {
        timeZone: "UTC",
        dateStyle: "medium",
        timeStyle: "long",
      })}
    </time>
  );

  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button
          type="button"
          size="sm"
          variant="ghost"
          data-testid="my-access-trigger"
        >
          {t("shell.header.myAccess.trigger")}
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="end"
        aria-labelledby={headingId}
        className="max-h-[min(70vh,36rem)] w-[min(92vw,420px)] overflow-y-auto p-0"
        data-testid="my-access-disclosure"
      >
        <div className="space-y-4 p-3">
          <div>
            <h3 id={headingId} className="text-sm font-semibold">
              {t("shell.header.myAccess.title")}
            </h3>
            <p className="text-muted mt-1 text-xs">
              {t("shell.header.myAccess.intro")}
            </p>
          </div>

          <section aria-labelledby={headingId + "-boundary"}>
            <h4 id={headingId + "-boundary"} className="text-xs font-semibold">
              {t("shell.header.myAccess.boundary")}
            </h4>
            <dl className="mt-2 grid grid-cols-2 gap-x-3 gap-y-2">
              <Detail label={t("shell.header.myAccess.user")}>
                {hasValue(user.user_id)
                  ? user.user_id
                  : t("shell.header.myAccess.notEstablished")}
              </Detail>
              <Detail label={t("shell.header.myAccess.tenant")}>
                {hasValue(user.tenant_id)
                  ? user.tenant_id
                  : t("shell.header.myAccess.notEstablished")}
              </Detail>
              <Detail label={t("shell.header.myAccess.cell")}>
                {hasValue(user.cell_id)
                  ? user.cell_id
                  : t("shell.header.myAccess.notEstablished")}
              </Detail>
            </dl>
          </section>

          {authority ? (
            <>
              <section aria-labelledby={headingId + "-membership"}>
                <h4
                  id={headingId + "-membership"}
                  className="text-xs font-semibold"
                >
                  {t("shell.header.myAccess.membership")}
                </h4>
                <dl className="mt-2 grid grid-cols-2 gap-x-3 gap-y-2">
                  <Detail label={t("shell.header.myAccess.membershipRevision")}>
                    {authority.membership_revision}
                  </Detail>
                  <Detail label={t("shell.header.myAccess.sourceRevision")}>
                    {authority.source_revision}
                  </Detail>
                  <Detail label={t("shell.header.myAccess.membershipSource")}>
                    {authority.membership_source === null
                      ? t("shell.header.myAccess.localDirectory")
                      : hasValue(authority.membership_source)
                        ? authority.membership_source
                        : t("shell.header.myAccess.notEstablished")}
                  </Detail>
                  <Detail label={t("shell.header.myAccess.groups")}>
                    {authority.group_ids.length > 0 ? (
                      <ul className="list-inside list-disc">
                        {authority.group_ids.map((groupId) => (
                          <li key={groupId} className="break-all">
                            {groupId}
                          </li>
                        ))}
                      </ul>
                    ) : (
                      t("shell.header.myAccess.noGroups")
                    )}
                  </Detail>
                </dl>
              </section>

              <section aria-labelledby={headingId + "-appointments"}>
                <h4
                  id={headingId + "-appointments"}
                  className="text-xs font-semibold"
                >
                  {t("shell.header.myAccess.appointments")}
                </h4>
                {appointments.length === 0 ? (
                  <p className="text-muted mt-2 text-sm">
                    {t("shell.header.myAccess.noAppointments")}
                  </p>
                ) : (
                  <ul className="mt-2 space-y-3">
                    {appointments.map((appointment) => (
                      <li
                        key={JSON.stringify([
                          appointment.issuer,
                          appointment.appointment_id,
                          appointment.revision,
                        ])}
                        className="border-subtle rounded-md border p-2"
                        data-testid="my-access-appointment"
                      >
                        <article className="space-y-3">
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <h5 className="text-xs font-semibold">
                              {t("shell.header.myAccess.appointment")}{" "}
                              <span className="break-all">
                                {appointment.appointment_id}
                              </span>{" "}
                              · {appointment.revision}
                            </h5>
                            <Badge
                              kind={statusTone(appointment.status)}
                              data-testid="my-access-appointment-status"
                            >
                              {t(
                                "shell.header.myAccess.appointmentStatus." +
                                  appointment.status,
                              )}
                            </Badge>
                          </div>

                          <dl className="grid grid-cols-2 gap-x-3 gap-y-2">
                            <Detail label={t("shell.header.myAccess.issuer")}>
                              {appointment.issuer}
                            </Detail>
                            <Detail label={t("shell.header.myAccess.verifier")}>
                              {appointment.verifier ??
                                t("shell.header.myAccess.notEstablished")}
                            </Detail>
                            <Detail
                              label={t("shell.header.myAccess.validFrom")}
                            >
                              {date(appointment.effective_at)}
                            </Detail>
                            <Detail
                              label={t("shell.header.myAccess.validUntil")}
                            >
                              {date(appointment.expires_at)}
                            </Detail>
                            <Detail
                              label={t("shell.header.myAccess.recordedAt")}
                            >
                              {date(appointment.recorded_at)}
                            </Detail>
                          </dl>

                          <p className="text-sm">
                            <span className="font-medium">
                              {t("shell.header.myAccess.reason")}
                            </span>{" "}
                            {t(
                              "shell.header.myAccess.reasonText." +
                                reasonTranslation(appointment.reason),
                            )}
                          </p>

                          <ul
                            aria-label={t("shell.header.myAccess.actions")}
                            className="space-y-2"
                          >
                            {appointment.actions.map((action) => {
                              const exactGrant =
                                authz.permissions.has(action.permission) &&
                                isExactCurrentGrant(
                                  authority,
                                  appointment,
                                  action,
                                  user,
                                  Math.max(authz.currentTime, Date.now()),
                                );
                              const state = actionDisplayState(
                                appointment,
                                action,
                                exactGrant,
                              );
                              const actionReason =
                                appointment.status === "revoked" ||
                                action.status === "revoked"
                                  ? "revoked"
                                  : appointment.status === "review_required" &&
                                      action.status === "allowed"
                                    ? reasonTranslation(appointment.reason)
                                    : !exactGrant && action.status === "allowed"
                                      ? "notEstablished"
                                      : reasonTranslation(action.reason);

                              return (
                                <li
                                  key={JSON.stringify([
                                    action.permission,
                                    action.resource_kind,
                                    action.resource_id,
                                  ])}
                                  className="border-subtle rounded border p-2"
                                  data-testid="my-access-action"
                                >
                                  <div className="flex flex-wrap items-center justify-between gap-2">
                                    <code className="text-xs break-all">
                                      {action.permission}
                                    </code>
                                    <Badge
                                      kind={statusTone(state)}
                                      data-testid="my-access-action-status"
                                    >
                                      {t(
                                        "shell.header.myAccess.actionStatus." +
                                          (state === "allowed"
                                            ? "available"
                                            : (state ?? "not_established")),
                                      )}
                                    </Badge>
                                  </div>
                                  <dl className="mt-2 grid grid-cols-2 gap-x-3 gap-y-2">
                                    <Detail
                                      label={t("shell.header.myAccess.effect")}
                                    >
                                      {t(
                                        "shell.header.myAccess.effectValue." +
                                          action.effect,
                                      )}
                                    </Detail>
                                    <Detail
                                      label={t(
                                        "shell.header.myAccess.resourceKind",
                                      )}
                                    >
                                      {hasValue(action.resource_kind)
                                        ? action.resource_kind
                                        : t(
                                            "shell.header.myAccess.notEstablished",
                                          )}
                                    </Detail>
                                    <Detail
                                      label={t(
                                        "shell.header.myAccess.resourceId",
                                      )}
                                    >
                                      {hasValue(action.resource_id)
                                        ? action.resource_id
                                        : t(
                                            "shell.header.myAccess.notEstablished",
                                          )}
                                    </Detail>
                                  </dl>
                                  {actionReason !==
                                    reasonTranslation(appointment.reason) && (
                                    <p className="text-muted mt-2 text-xs">
                                      <span className="font-medium">
                                        {t("shell.header.myAccess.reason")}
                                      </span>{" "}
                                      {t(
                                        "shell.header.myAccess.reasonText." +
                                          actionReason,
                                      )}
                                    </p>
                                  )}
                                </li>
                              );
                            })}
                          </ul>
                        </article>
                      </li>
                    ))}
                  </ul>
                )}
              </section>
            </>
          ) : (
            <p className="text-muted text-sm">
              {t("shell.header.myAccess.unavailable")}
            </p>
          )}
        </div>
      </PopoverContent>
    </Popover>
  );
}
