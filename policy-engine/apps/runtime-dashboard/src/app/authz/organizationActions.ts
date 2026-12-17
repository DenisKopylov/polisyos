/** Apply the same current subject and order checks to commands and their explanations. */
import type { AuthMePayload } from "@/api/validators";

type OrganizationAuthority = NonNullable<
  AuthMePayload["organization_authority"]
>;
type OrganizationAppointment = OrganizationAuthority["appointments"][number];
type OrganizationAction = OrganizationAppointment["actions"][number];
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
): boolean {
  return (
    belongsToCurrentBoundary(appointment, user) &&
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

export function deriveCurrentPermissions(
  user: AuthMePayload | undefined,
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
    const hasCurrentExactAllow = authority.appointments.some((appointment) =>
      appointment.actions.some(
        (action) =>
          action.permission === permission &&
          isExactCurrentGrant(authority, appointment, action, user),
      ),
    );
    if (!hasCurrentExactAllow) {
      permissions.delete(permission);
    }
  }

  return permissions;
}
