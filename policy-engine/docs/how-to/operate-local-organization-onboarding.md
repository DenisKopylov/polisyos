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

## Pin an offline login key

For an isolated offline installation, bind one approved package to one public login key.
The operator-provided key profile repeats the package pin, tenant, cell, issuer, audience,
and JWT key ID. The configured provider must have exactly that issuer and audience, allow
only that key ID, and have no prior JWKS lookup. Bind the provider before passing it to the
runtime.

    from polisyos.core.security import SPIFFEIdentityProvider
    from polisyos.runtime.http.services.organization_installation import (
        OrganizationLocalIdentityKey,
    )

    profile = approved.read()
    source = profile.membership_source
    login_key_id = "organization-login-2026-12"
    local_identity_key = OrganizationLocalIdentityKey(
        approved_package_sha256=approved.sha256,
        tenant_id=source.tenant_id,
        cell_id=source.cell_id,
        issuer=source.issuer,
        audience=source.audience,
        key_id=login_key_id,
        public_key_pem=operator_verified_public_key_pem,
    )
    installation = OrganizationInstallation(
        ledger_path=directory_path,
        packages=(approved,),
        local_identity_key=local_identity_key,
    )
    configured_identity = SPIFFEIdentityProvider(
        keycloak_issuer_url=source.issuer,
        keycloak_jwks_uri=f"{source.issuer}/jwks",
        expected_audience=source.audience,
        allowed_jwt_kids=frozenset({login_key_id}),
    )
    offline_identity = installation.bind_identity_provider(configured_identity)
    app = create_runtime_api_app(
        organization_installation=installation,
        identity_provider=offline_identity,
        **local_runtime,
    )

The bound provider verifies bearer tokens with the supplied public key and does not fetch or
fall back to the JWKS URI. It checks the normalized tenant and cell claims against this profile
before returning claims to authorization. A second tenant in the same registry stays outside this
profile. The profile installation receipt stores the public-key fingerprint.
Changing only the key while reusing the package pin is refused on ledger reopen. Keep the
private signing key with the issuer. This local-key mode accepts one organization package.
Ordinary installations without a local-key profile continue using their configured provider.

## Offline freshness and synchronization

Set `membership_source.max_event_age_seconds` to the approved offline interval for the local
organization. Each signed membership snapshot is checked from its own `event_at`. The latest
snapshot must remain within that interval for authenticated operations to continue. The first
stale read records that exact expired revision in the local ledger and refuses access with
`organization_membership_snapshot_stale`.

The workspace and its ownership record remain in the ledger after expiry. Reopening the app with
the original installation package verifies the same package pin and preserves later synchronized
membership revisions and local work.
A clock correction cannot reactivate a revision already recorded as stale. After synchronization,
a newer valid signed membership event can resume access if its tenant, cell, issuer, audience,
signature and freshness checks all pass. The bootstrap package is not a membership feed.
Profile installation and freshness checks use local package bytes and the ledger. During a full
outage, bearer authentication still requires the configured identity provider to have the issuer's
verified public keys locally available.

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
