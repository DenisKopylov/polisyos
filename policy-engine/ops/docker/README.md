# Docker Operations

- Owner: `team-ops`
- Artifact type: `local-runtime-infrastructure`

`ops/docker/` owns Docker and compose assets used by local or operational
infrastructure.

## Linux arm64 CPU release

Use the verified Python 3.14 wheel built from the same revision as the lock and
the vendored odfpy wheel. Place that single wheel in `_build/dist/`. Supply the
two expected SHA-256 values from the independent release receipt. From the
product directory run

```sh
docker build --platform linux/arm64 --target cpu-reproducible \
  -f Dockerfile.reproducible -t policyos:cpu \
  --build-arg WHEEL_SHA256="${WHEEL_SHA256:?}" \
  --build-arg LOCK_SHA256="${LOCK_SHA256:?}" .
docker run --rm --network none --read-only --tmpfs /tmp policyos:cpu
```

The Dockerfile-specific ignore file limits the build context to the release
inputs. Use BuildKit. The pinned Python image supplies the Debian packages,
checked against their sorted name/version inventory. The uv image supplies the
installer. Only the locked runtime dependencies are resolved during the build.
The default command imports the installed package and method runner as UID
10001 and prints the interpreter, application path and inventory digest.
The image retains `/opt/release/system.tsv` and `/opt/release/installed.json`
for inspection. This smoke check covers the Linux arm64 CPU runtime only.
Worker environments and other architectures require separate qualification.
