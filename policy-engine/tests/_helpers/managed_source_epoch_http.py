"""Exercise one managed-source epoch transition through the Runtime HTTP route."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core import FileSystemSignedArtifactEvidenceRepository
from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.core.security.authz import OPAClient
from polisyos.core.security.cell import CellSpec, CellTier, TenantSpec
from polisyos.core.security.identity import PolicyOSRole, SPIFFEIdentityProvider
from polisyos.core.security.registry import CellRegistry
from polisyos.core.security.tenant_context import (
    clear_tenant_context,
    get_current_cell_id,
    get_current_tenant_id_or_none,
    tenant_scope,
)
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.quality.epoch_deployment import (
    EpochDeploymentConfig,
    EpochStalenessReadSelection,
    build_epoch_deployment,
)
from polisyos.runtime.quality.epoch_transition_origin import FileEpochTransitionOriginOwner
from polisyos.runtime.quality.epoch_transition_verification import (
    configure_epoch_decision_validity_owner,
)
from tests._helpers.runtime_http import (
    build_runtime_api_env_with_fixture_catalog,
    close_runtime_api_env,
)
from tests.unit.runtime.http.test_organization_authority import _loopback_jwks

_RUN_ID = "actual-node-run"
_AUDIENCE = "managed-source-epoch-runtime"
_KEY_ID = "local-oidc-0"


@dataclass(frozen=True, slots=True)
class ManagedSourceEpochHTTPReadback:
    """Return the three route projections that distinguish epoch time scopes."""

    run_id: str
    pre_transition_projection: dict[str, Any]
    current_projection: dict[str, Any]
    historical_projection: dict[str, Any]
    pre_transition_query_context_ref: str
    current_query_context_ref: str
    historical_query_context_ref: str


def _projection(response: Any, *, coordinate: str) -> dict[str, Any]:
    if response.status_code != 200:
        raise AssertionError(
            f"epoch-staleness route failed at {coordinate}: {response.status_code}: {response.text}"
        )
    payload = response.json()
    projection = payload.get("projection")
    if not isinstance(projection, dict):
        raise AssertionError(f"epoch-staleness route omitted projection at {coordinate}")
    return projection


@contextmanager
def _local_opa(policy_root: Path, stdout_path: Path) -> Iterator[str]:
    opa = shutil.which("opa")
    assert opa is not None, "Install the repository's OPA executable to run the Runtime case"
    policies = sorted(
        path for path in policy_root.glob("*.rego") if not path.stem.endswith("_test")
    )
    assert policies
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    address = f"127.0.0.1:{port}"
    with stdout_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [
                opa,
                "run",
                "--server",
                "--skip-version-check",
                "--addr",
                address,
                *(str(path) for path in policies),
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            url = f"http://{address}"
            deadline = time.monotonic() + 10
            while process.poll() is None and time.monotonic() < deadline:
                connection = HTTPConnection("127.0.0.1", port, timeout=0.5)
                try:
                    connection.request("GET", "/health")
                    with connection.getresponse() as response:
                        assert response.status == 200
                except (OSError, HTTPException):
                    time.sleep(0.05)
                    continue
                finally:
                    connection.close()
                break
            else:
                raise AssertionError(f"local OPA did not become ready: {stdout_path.read_text()}")
            yield url
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=4)


def _signed_headers(
    *, tenant_id: str, cell_id: str, issuer: str, key: Ed25519PrivateKey, role: PolicyOSRole
) -> dict[str, str]:
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": f"managed-source-{role.value}-{tenant_id}",
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "iss": issuer,
            "aud": _AUDIENCE,
            "iat": now,
            "exp": now + timedelta(minutes=5),
            "jti": uuid4().hex,
            "realm_access": {"roles": [f"polisyos_{role.value}"]},
            "amr": ["pwd", "mfa"],
        },
        key,
        algorithm="EdDSA",
        headers={"kid": _KEY_ID},
    )
    return {"Authorization": f"Bearer {token}", "X-Tenant-ID": tenant_id}


def assert_managed_source_epoch_http_readback(
    *,
    root: Path,
    store: FileSystemCAS,
    packet_ref: ArtifactRef,
    transition_ref: ArtifactRef,
    native_query_context_ref: str,
    deployment_config: EpochDeploymentConfig,
    historical_cutoff: datetime,
    monkeypatch: pytest.MonkeyPatch,
) -> ManagedSourceEpochHTTPReadback:
    """Read the signed same-source transition through the secured Runtime route.

    ``root`` is the enclosing test-owned directory. ``store.root`` is the real
    CAS root and contains ``runs/actual-node-run``. The current request, the
    pre-transition transaction cutoff, and the latest supported transaction
    coordinate each receive an exact query-context selection.

    A loopback issuer signs the owned and foreign analysts. Runtime verifies
    JWKS and enforces the canonical policy through the local OPA server. A
    separate local operator reads the transaction range for the setup.
    """
    tenant_id = get_current_tenant_id_or_none()
    cell_id = get_current_cell_id()
    if not tenant_id or not cell_id:
        raise ValueError("managed_source_http_readback_requires_active_tenant_and_cell")
    if historical_cutoff.tzinfo is None or historical_cutoff.utcoffset() is None:
        raise ValueError("managed_source_http_readback_cutoff_must_be_timezone_aware")
    if Path(deployment_config.evidence_cas_root or "").resolve() != Path(store.root).resolve():
        raise ValueError("managed_source_http_readback_epoch_config_store_mismatch")

    repository_root = Path(__file__).resolve().parents[2]
    store_root = Path(store.root).resolve()
    case_root = root.resolve()
    fixture_parent = case_root.parent if case_root == store_root else case_root
    fixture_parent.mkdir(parents=True, exist_ok=True)

    runtime_env: dict[str, object] | None = None
    client: TestClient | None = None
    with (
        TemporaryDirectory(prefix="managed-source-http-", dir=fixture_parent) as fixture_dir,
        ExitStack() as authorities,
    ):
        fixture_path = Path(fixture_dir)
        monkeypatch.setenv("POLISYOS_CACHE_HOME", (fixture_path / "runtime-cache").as_posix())
        try:
            with clear_tenant_context():
                runtime_env = build_runtime_api_env_with_fixture_catalog(
                    fixture_path,
                    include_test_client=False,
                    app_kwargs={"repo_root": repository_root},
                    monkeypatch=monkeypatch,
                )
            key = Ed25519PrivateKey.generate()
            (issuer,) = authorities.enter_context(_loopback_jwks((key,)))
            identity = SPIFFEIdentityProvider(
                keycloak_issuer_url=issuer,
                keycloak_jwks_uri=f"{issuer}/jwks",
                expected_audience=_AUDIENCE,
                allowed_cell_ids=frozenset({cell_id}),
                allowed_jwt_kids=frozenset({_KEY_ID}),
            )
            opa_client = OPAClient(
                opa_url=authorities.enter_context(
                    _local_opa(
                        repository_root / "ops/policy/policies", root / "managed-source-opa.log"
                    )
                )
            )
            foreign_tenant_id = str(uuid5(NAMESPACE_URL, f"managed-source:{tenant_id}"))
            registry = CellRegistry()
            cell = CellSpec(
                cell_id=cell_id, tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=50
            )
            registry.register_cell(cell)
            for selected_tenant_id in (tenant_id, foreign_tenant_id):
                registry.register_tenant(
                    TenantSpec(
                        tenant_id=selected_tenant_id,
                        name=f"managed-source-{selected_tenant_id}",
                        region=cell.region,
                    ),
                    cell.cell_id,
                )
            fixture_container = runtime_env["app"].state.runtime_container
            with clear_tenant_context():
                app = create_runtime_api_app(
                    cas_root=store_root,
                    core_runs_root=store_root / "runs",
                    repo_root=repository_root,
                    catalog_source_selection=fixture_container.config.catalog_source_selection,
                    enable_security_middlewares=True,
                    allow_fixture_identity=False,
                    allow_unscoped_artifacts=False,
                    identity_provider=identity,
                    cell_registry=registry,
                    opa_client=opa_client,
                )
            client = TestClient(app)
            headers = _signed_headers(
                tenant_id=tenant_id,
                cell_id=cell_id,
                issuer=issuer,
                key=key,
                role=PolicyOSRole.ANALYST,
            )
            foreign_headers = _signed_headers(
                tenant_id=foreign_tenant_id,
                cell_id=cell_id,
                issuer=issuer,
                key=key,
                role=PolicyOSRole.ANALYST,
            )
            operator_headers = _signed_headers(
                tenant_id=tenant_id,
                cell_id=cell_id,
                issuer=issuer,
                key=key,
                role=PolicyOSRole.ADMIN,
            )
            path = f"/api/v1/temporal/runs/{_RUN_ID}/epoch-staleness"

            with client, ExitStack() as session:
                assert client.portal is not None
                session.callback(client.portal.call, opa_client.close)
                container = client.app.state.runtime_container
                context = container.runtime_api_context
                owner = container.decision_validity_service
                context.run_index.refresh(force=True)
                run = context.run_index.get_run(_RUN_ID)
                if (
                    run.details.status != "completed"
                    or run.details.tenant_id != tenant_id
                    or run.details.cell_id != cell_id
                    or run.decision_packet_ref != packet_ref
                ):
                    raise AssertionError("managed-source HTTP run does not bind the selected case")

                baseline = _projection(
                    client.get(path, headers=headers), coordinate="unselected current scope"
                )
                if baseline["status"] != "not_established":
                    raise AssertionError(
                        "unselected signed transition unexpectedly changed the route"
                    )

                capability_response = client.get(
                    "/api/v1/temporal/capabilities",
                    headers=operator_headers,
                    params={"run_id": _RUN_ID},
                )
                if capability_response.status_code != 200:
                    raise AssertionError(
                        "temporal capabilities failed: "
                        f"{capability_response.status_code}: {capability_response.text}"
                    )
                tx_range = capability_response.json()["capabilities"]["tx_range"]
                latest_raw = tx_range.get("latest")
                if not isinstance(latest_raw, str):
                    raise AssertionError("managed-source run has no latest transaction coordinate")
                latest_tx = datetime.fromisoformat(latest_raw.replace("Z", "+00:00"))
                if latest_tx.tzinfo is None or latest_tx.utcoffset() is None:
                    raise AssertionError("latest transaction coordinate is not timezone-aware")
                if historical_cutoff >= latest_tx:
                    raise AssertionError("pre-transition cutoff is not earlier than latest tx time")

                historical_params = {"tx_at": historical_cutoff.isoformat()}
                latest_params = {"tx_at": latest_tx.isoformat()}
                pre_transition = _projection(
                    client.get(path, headers=headers, params=historical_params),
                    coordinate="pre-transition tx_at",
                )
                historical = _projection(
                    client.get(path, headers=headers, params=latest_params),
                    coordinate="latest selected tx_at",
                )
                if pre_transition["status"] != "not_established":
                    raise AssertionError("pre-transition route scope promoted the new transition")

                served_contexts = (
                    str(baseline["requested_query_context_ref"]),
                    str(pre_transition["requested_query_context_ref"]),
                    str(historical["requested_query_context_ref"]),
                )
                if len(set(served_contexts)) != len(served_contexts):
                    raise AssertionError(
                        "managed-source route scopes did not bind distinct contexts"
                    )

                deployment = build_epoch_deployment(deployment_config)
                runtime_store = owner._store
                origins = FileEpochTransitionOriginOwner(
                    root=store_root / "local-source-transition-origins",
                    artifacts=runtime_store,
                    signed_artifacts=FileSystemSignedArtifactEvidenceRepository(runtime_store),
                    signing_profiles=deployment,
                )
                with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                    verifier = configure_epoch_decision_validity_owner(
                        owner=owner,
                        origins=origins,
                    )

                with (
                    tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id),
                    deployment.composition_scope(runtime_artifact_store=runtime_store),
                ):
                    native_readback = verifier.read_staleness_transition(
                        decision_packet_ref=packet_ref,
                        transition_artifact_ref=transition_ref,
                        requested_query_context_ref=native_query_context_ref,
                    )
                    if native_readback is None:
                        verifier.verify(
                            transition_artifact_ref=transition_ref,
                            requested_query_context_ref=native_query_context_ref,
                            expected_authority_purpose="decision_validity_epoch_transition",
                        )
                        raise AssertionError(
                            "fresh Runtime store did not reopen the completed scope"
                        )

                selections = tuple(
                    EpochStalenessReadSelection(
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                        decision_packet_ref=packet_ref,
                        transition_artifact_ref=transition_ref,
                        requested_query_context_ref=served_ref,
                        native_requested_query_context_ref=native_query_context_ref,
                    )
                    for served_ref in served_contexts
                )
                context.temporal.configure_epoch_staleness_reader(verifier, selections)

                with deployment.composition_scope(runtime_artifact_store=runtime_store):
                    current = _projection(
                        client.get(path, headers=headers), coordinate="current selected scope"
                    )
                    pre_transition = _projection(
                        client.get(path, headers=headers, params=historical_params),
                        coordinate="selected pre-transition tx_at",
                    )
                    selected_history = _projection(
                        client.get(path, headers=headers, params=latest_params),
                        coordinate="selected latest tx_at",
                    )
                    foreign = client.get(path, headers=foreign_headers)
                    if foreign.status_code not in (403, 404) or "projection" in foreign.json():
                        raise AssertionError(
                            "foreign signed analyst received the selected run's epoch projection"
                        )

                (root / "managed-source-http-observed.json").write_text(
                    json.dumps(
                        {
                            "current": current,
                            "pre_transition": pre_transition,
                            "latest": selected_history,
                            "native_runtime_reader_status": native_readback.status.value,
                            "foreign_tenant_status": foreign.status_code,
                            "transaction_range_reader_role": PolicyOSRole.ADMIN.value,
                            "epoch_staleness_reader_role": PolicyOSRole.ANALYST.value,
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                if (
                    current["status"] != "revalidation_required"
                    or current["decision_validity_status"] != "review_required"
                    or current["revalidation_required"] is not True
                    or current["current_epoch_ref"] is not None
                    or current["open_world_risk"]["promotion_frozen"] is not True
                    or len(current["scoped_epoch_refs"]) != 2
                    or len(current["lineage"]) != 1
                    or not current["lineage"][0]["trigger_event_refs"]
                ):
                    raise AssertionError(
                        "selected current route did not hold on the signed source change"
                    )
                if (
                    pre_transition["status"] != "not_established"
                    or pre_transition["decision_validity_status"] is not None
                    or pre_transition["scoped_epoch_refs"] != []
                    or pre_transition["lineage"] != []
                ):
                    raise AssertionError("pre-transition route history consumed a later evaluation")
                owner_as_of_raw = selected_history.get("owner_as_of")
                if (
                    selected_history["status"] != "revalidation_required"
                    or selected_history["decision_validity_status"] != "review_required"
                    or not isinstance(owner_as_of_raw, str)
                    or datetime.fromisoformat(owner_as_of_raw.replace("Z", "+00:00")) > latest_tx
                    or selected_history["requested_query_context_ref"] != served_contexts[2]
                ):
                    raise AssertionError(
                        "selected historical route readback lost its tx-time binding"
                    )

                return ManagedSourceEpochHTTPReadback(
                    run_id=_RUN_ID,
                    pre_transition_projection=pre_transition,
                    current_projection=current,
                    historical_projection=selected_history,
                    pre_transition_query_context_ref=str(
                        pre_transition["requested_query_context_ref"]
                    ),
                    current_query_context_ref=str(current["requested_query_context_ref"]),
                    historical_query_context_ref=str(
                        selected_history["requested_query_context_ref"]
                    ),
                )
        finally:
            if runtime_env is not None:
                close_runtime_api_env(runtime_env)
            if client is not None:
                with suppress(Exception):
                    client.close()
