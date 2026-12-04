# tools/ops_runners/release

Release-gate helpers for version checks, compatibility release readiness,
release notes, artifact sizing, canary execution, vulnerability report
evaluation, and snapshot staging.

Use the unified entry point:

```bash
polisyos-tools release --help
```

Operational rules:

- Release tools should be deterministic and safe to run repeatedly.
- Compatibility release gates are report-only in Phase 5.10; pass
  `--fail-on-contract-errors` only when validating the metadata contract shape.
- Phase 6.3 promotes the combined operability, release topology,
  compatibility, workflow-permission, OIDC, SBOM, provenance, and security
  checks through `polisyos-tools release check-operability-release-gates
  --fail-closed`.
- Snapshot/staging tools must declare their upstream dependencies in
  `tools.registry`.

- Prefer structured outputs and timing records for release evidence.

## Local installed Depth-N input

Stage the native owner artifacts from the Git tree named by the independently
pinned, signed local release manifest. Use a new output directory.

```bash
polisyos-tools release stage-n10-install-companion \
  --checkout /path/to/checkout --output /path/to/new/companion \
  --release-manifest "$RELEASE_MANIFEST" --release-signature "$RELEASE_SIGNATURE" \
  --release-public-key "$RELEASE_PUBLIC_KEY" --release-manifest-sha256 "$RELEASE_SHA256" \
  --release-public-key-sha256 "$RELEASE_KEY_SHA256" \
  --data-public-key "$DATA_PUBLIC_KEY" --data-public-key-sha256 "$DATA_KEY_SHA256"
```

The result contains a `data/` tree and deterministic `data-manifest.json`.
The native N10a proof-head inputs come from their pinned ancestor commit and
appear under `owner-history/` with separate Git identities.
An additional verified Git input can be admitted with `--member` and its exact
product-relative path. The selection records the native declarations and the
chosen additions. The installed worker establishes the actual read scope.

Sign the unchanged JSON with the distinct data publisher key using the detached
Ed25519 release-signing procedure. Keep the signature and public key outside `data/`.
Configure `InstalledDepthOwnerInput` with the actual released wheel, `data/`,
and both independently pinned signed manifests. This is a local reproduction
input with `authority_effect: none`.
