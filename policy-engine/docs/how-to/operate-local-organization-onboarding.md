# Operate local organization onboarding

Use the secure `dev` deployment with a registered tenant and cell, a verified OIDC
directory feed, and a local onboarding profile. The deployment operator selects
the exact initial owner, standby, enrollment deadline, and sealed trial corpus.
The data holder supplies a signed grant for the administrator's scope and purpose.
Independent verifiers check appointments for the intended actions. A document
without its independent verification is shown as `review_required`.

## Install approved profiles together

Supply `organization_installation` to the local `create_runtime_api_app` factory.
The deployment operator provides the approved SHA-256 values independently of
the bytes being installed. Keep the signing keys with the directory, issuer
and independent verifier. The runtime uses their public verification keys.
A request cannot supply a package or select a verifier.

```python
from polisyos.runtime.http.services.organization_installation import (
    ApprovedOrganizationPackage,
    OrganizationInstallation,
)

installation = OrganizationInstallation(
    ledger_path=directory_path,
    packages=tuple(
        ApprovedOrganizationPackage(payload=path.read_bytes(), sha256=approved_pin)
        for path, approved_pin in approved_files
    ),
)
app = create_runtime_api_app(organization_installation=installation, **local_runtime)
```

Use the same protected local configuration for `local_runtime` as for a single
workspace. Omit the separate ledger and invitation arguments. Register each
tenant and cell before startup. The configured identity provider must accept
the package issuer and audience. The package pin covers the complete set of
individually signed membership events, group bindings, finite freshness period,
permitted source IDs, owner, standby, trial configuration and appointment evidence.
Serialize each `OrganizationProfilePackage` once and keep those exact bytes.

The signed owner document names the deputy, term, role and exact create
resource. Its appointment must authorize both the empty create and read requests.
The owner must already have the administrator role in the signed directory.
A permitted source still needs a current holder grant for its specific use.
Use separate SQLite files for the organization ledger and source rights. Each
rights journal keeps the approved source list when reopened. Multiple consumers
may share a journal with the same selection. A conflicting selection stops startup.
The signed two-organization example is in
[`test_organization_installation.py`](../../tests/unit/runtime/http/test_organization_installation.py).

The ledger commits the selected profiles together. Check one
`profile_installed` event per tenant and cell with the approved revision and
fingerprint. A conflicting revision stops installation. Exact replay preserves
later membership changes, revocations and ownership transfers. Use the current
directory feed and handoff procedures for changes after enrollment.

## Activate and verify

1. Sign in through the configured issuer. Send the bearer token and `X-Tenant-ID`
   to `POST /api/v1/organization/onboarding` to activate the enrolled workspace.
   Record the returned ownership revision.
2. Send the source selection to `POST /api/v1/fabric/private-sources/discover` and
   `POST /api/v1/fabric/private-sources/materialize`. Record the selected
   `fabric.data_snapshot` receipt, including its manifest profile.
3. Send the same source request, selected snapshot, and trial observations to
   `POST /api/v1/organization/operator-trials`. The server reopens the authorized
   source before writing the diagnostic receipt. Retrieve that receipt through
   `GET /api/v1/organization/operator-trials/{event_id}` after restart.
   The result measures the local mechanism and has zero production sample credit.
4. Give support the exact case job ID. A separately appointed support principal
   reads `GET /api/v1/control/jobs/{job_id}/support-status`.

## Transfer and revoke

1. The preappointed standby signs in and sends the recorded ownership revision as
   `expected_revision` to `POST /api/v1/organization/ownership/transfer`.
   The response carries the next revision. The transfer disables the former
   account's local membership and leaves the job in its existing tenant and cell.
2. Use a freshly issued bearer token from the same configured issuer to confirm
   `GET /api/v1/organization/onboarding` and the selected trial receipt. The
   identity in the new token must match the successor's issuer, audience and
   subject. Support continues with the recorded job ID.
3. For an independent emergency stop, the current owner sends the exact member
   identity and current membership revision to
   `POST /api/v1/organization/members/emergency-revoke`. Confirm a denial using
   the withdrawn principal's token. A delayed directory update does not clear
   this stop. A stale revision requires a current read before retrying.
