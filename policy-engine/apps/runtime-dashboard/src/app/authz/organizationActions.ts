/** Apply the same current subject and order checks to commands and their explanations. */
import type { AuthMePayload } from "@/api/validators";
import { containedClockBoundary } from "@/shared/lib/domain/temporal";

type OrganizationAuthority = NonNullable<
  AuthMePayload["organization_authority"]
>;
type OrganizationAppointment = OrganizationAuthority["appointments"][number];
type OrganizationAction = OrganizationAppointment["actions"][number];

export function isAppointmentCurrentAt(
  appointment: OrganizationAppointment,
  now = Date.now(),
): boolean {
  const effectiveAt = containedClockBoundary(appointment.effective_at, "start");
  const expiresAt = containedClockBoundary(appointment.expires_at, "end");
  return (
    effectiveAt !== null &&
    expiresAt !== null &&
    effectiveAt <= now &&
    now < expiresAt
  );
}

export function nextOrganizationAppointmentBoundary(
  user: AuthMePayload | undefined,
  now: number,
): number | null {
  let next: number | null = null;
  for (const appointment of user?.organization_authority?.appointments ?? []) {
    for (const boundary of [
      containedClockBoundary(appointment.effective_at, "start"),
      containedClockBoundary(appointment.expires_at, "end"),
    ]) {
      if (
        boundary !== null &&
        boundary > now &&
        (next === null || boundary < next)
      ) {
        next = boundary;
      }
    }
  }
  return next;
}

export function hasValue(value: string | null | undefined): value is string {
  return typeof value === "string" && value.trim().length > 0;
}

export function belongsToCurrentBoundary(
  appointment: OrganizationAppointment,
  user: AuthMePayload,
): boolean {
  return (
    hasValue(user.user_id) &&
    hasValue(user.tenant_id) &&
    hasValue(user.cell_id) &&
    appointment.subject === user.user_id &&
    appointment.tenant_id === user.tenant_id &&
    appointment.cell_id === user.cell_id
  );
}

export function isExactCurrentGrant(
  authority: OrganizationAuthority,
  appointment: OrganizationAppointment,
  action: OrganizationAction,
  user: AuthMePayload,
  now = Date.now(),
): boolean {
  return (
    belongsToCurrentBoundary(appointment, user) &&
    isAppointmentCurrentAt(appointment, now) &&
    appointment.status === "verified" &&
    action.status === "allowed" &&
    action.effect === "allow" &&
    user.permissions.includes(action.permission) &&
    authority.action_status[action.permission] ===
      "organization_appointment_verified" &&
    hasValue(action.resource_kind) &&
    hasValue(action.resource_id)
  );
}

export function governedOrganizationPermissions(
  user: AuthMePayload | undefined,
): Set<string> {
  const authority = user?.organization_authority;
  const governed = new Set(Object.keys(authority?.action_status ?? {}));
  for (const appointment of authority?.appointments ?? []) {
    for (const action of appointment.actions) {
      governed.add(action.permission);
    }
  }
  return governed;
}

export function hasCurrentExactGrantForPermission(
  user: AuthMePayload | undefined,
  permission: string,
  now = Date.now(),
): boolean {
  const authority = user?.organization_authority;
  if (!user || !authority) return false;
  return authority.appointments.some((appointment) =>
    appointment.actions.some(
      (action) =>
        action.permission === permission &&
        isExactCurrentGrant(authority, appointment, action, user, now),
    ),
  );
}

export function hasCurrentExactGrantAtCurrentTime(
  user: AuthMePayload | undefined,
  permission: string,
  notBefore = 0,
): boolean {
  return hasCurrentExactGrantForPermission(
    user,
    permission,
    Math.max(notBefore, Date.now()),
  );
}

export function deriveCurrentPermissions(
  user: AuthMePayload | undefined,
  now = Date.now(),
): Set<string> {
  const permissions = new Set(user?.permissions ?? []);
  const authority = user?.organization_authority;
  if (!user || !authority) {
    return permissions;
  }

  const governed = governedOrganizationPermissions(user);

  for (const permission of governed) {
    if (!permissions.has(permission)) {
      continue;
    }
    if (!hasCurrentExactGrantForPermission(user, permission, now)) {
      permissions.delete(permission);
    }
  }

  return permissions;
}
