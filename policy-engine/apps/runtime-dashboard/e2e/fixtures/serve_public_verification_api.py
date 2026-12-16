"""Run the real Runtime API with an explicitly test-only verification-report key."""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

if TYPE_CHECKING:
    from collections.abc import Callable

import uvicorn

from polisyos.core import artifacts
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.route_contexts import iter_runtime_route_contexts


def _write_private_json(path: Path, payload: dict[str, object]) -> None:
    """Write JSON for local fixture coordination with owner-only permissions."""
    if path.is_symlink() or (path.exists() and path.stat().st_nlink != 1):
        raise RuntimeError("signature_fixture_private_file_unavailable")
    path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    path.chmod(0o600)


def _atomic_write(path: Path, data: bytes, mode: int) -> None:
    """Restore exact fixture bytes without exposing a partially written signature."""
    descriptor, temporary_name = tempfile.mkstemp(prefix=".signature-recovery-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


class _SignatureRecoverySupervisor(threading.Thread):
    """Restore the one fixture signature if its separate controller exits."""

    def __init__(
        self,
        process: subprocess.Popen[bytes],
        signature_path: Path,
        original_signature: bytes,
        original_mode: int,
        receipt_path: Path,
        read_blob_receipt: Callable[[], tuple[str, int]],
        expected_blob_sha256: str,
        expected_blob_byte_size: int,
    ) -> None:
        super().__init__(name="signature-fixture-recovery", daemon=True)
        self.process = process
        self.signature_path = signature_path
        self.original_signature = original_signature
        self.original_mode = original_mode
        self.receipt_path = receipt_path
        self.read_blob_receipt = read_blob_receipt
        self.expected_blob_sha256 = expected_blob_sha256
        self.expected_blob_byte_size = expected_blob_byte_size
        self._lock = threading.Lock()
        self._recovered = False
        self.returncode: int | None = None

    def restore(self, returncode: int | None) -> None:
        """Write the original bytes and an independently measured recovery receipt."""
        with self._lock:
            self.returncode = returncode
            if self._recovered:
                return
            _atomic_write(self.signature_path, self.original_signature, self.original_mode)
            observed = self.signature_path.read_bytes()
            observed_mode = stat.S_IMODE(self.signature_path.stat().st_mode)
            blob_sha256, blob_byte_size = self.read_blob_receipt()
            receipt = {
                "restored": observed == self.original_signature,
                "sha256": hashlib.sha256(observed).hexdigest(),
                "byte_size": len(observed),
                "mode": observed_mode,
                "record_blob_unchanged": (
                    blob_sha256 == self.expected_blob_sha256
                    and blob_byte_size == self.expected_blob_byte_size
                ),
                "record_blob_sha256": blob_sha256,
                "record_blob_byte_size": blob_byte_size,
                "controller_exit_code": returncode,
            }
            _write_private_json(self.receipt_path, receipt)
            self._recovered = receipt["restored"] is True and observed_mode == self.original_mode

    def run(self) -> None:
        self.restore(self.process.wait())


def main() -> None:
    """Issue a real report fixture, isolate signature control, and serve Runtime."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture-root", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8017)
    args = parser.parse_args()
    root = args.fixture_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    os.umask(0o077)
    station = Path(tempfile.mkdtemp(prefix="report-fixture-", dir=root))
    station.chmod(0o700)
    pair = artifacts.KeyPair.generate()
    private_key = station / "report-private.pem"
    private_key.write_bytes(pair.private_pem())
    private_key.chmod(0o600)
    (station / "report-public.pem").write_bytes(pair.public_pem())
    configuration = station / "report-configuration.json"
    configuration.write_text(
        json.dumps(
            {
                "issuer_id": "browser-test-verification-report-issuer",
                "private_key_path": "report-private.pem",
                "trusted_keys": [
                    {
                        "public_key_path": "report-public.pem",
                        "issuer_id": "browser-test-verification-report-issuer",
                        "purposes": ["public_decision_verification_record"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    os.environ["POLISYOS_PUBLIC_VERIFICATION_CONFIG"] = str(configuration)
    cas_root = station / "runtime-cas"
    app = create_runtime_api_app(
        cas_root=cas_root,
        core_runs_root=station / "runs",
        allow_fixture_identity=False,
    )
    service = app.state.runtime_container.public_decision_verification_service
    title = "Candidate document from the real verification service"
    record_id = service.issue(
        decision_id="browser-test-candidate",
        public_document={"title": title, "candidate_only": True},
        issued_at=datetime.now(UTC),
    )
    verified = service.verify(record_id)
    if verified.report_authentication != "verified" or verified.promoted_record is not None:
        raise RuntimeError("browser fixture requires an authenticated report without promotion")

    # Included routers may not have a path on the outer dispatch object.
    registered_routes = sorted(
        {
            f"{method} {path}"
            for matcher, context in iter_runtime_route_contexts(app.routes)
            for route in (context if context is not None else matcher,)
            if (path := getattr(route, "path", None))
            for method in (getattr(route, "methods", None) or ("WEBSOCKET",))
        }
    )
    test_routes = [route for route in registered_routes if "__test__" in route]
    openapi_test_paths = [
        str(route_path)
        for route_path in app.openapi().get("paths", {})
        if "__test__" in str(route_path)
    ]
    if test_routes or openapi_test_paths:
        raise RuntimeError("public_verification_fixture_test_route_registered")

    verification_root = cas_root / "runtime" / "public-verification"
    entry = json.loads((verification_root / "issued" / f"{record_id}.json").read_bytes())
    store = artifacts.FileSystemCAS(verification_root / "cas")
    record_ref = artifacts.ArtifactID.model_validate(entry["record_artifact_ref"])
    blob_buffer = io.BytesIO()
    record_blob_receipt = store.copy_member_to(record_ref, "blob", blob_buffer)
    signature_path = store._sig_path(record_ref)
    if signature_path.is_symlink():
        raise RuntimeError("public_verification_signature_symlink")
    original_signature = store.get_signature_bytes(record_ref)
    original_mode = stat.S_IMODE(signature_path.stat().st_mode)
    signature_sha256 = hashlib.sha256(original_signature).hexdigest()
    token = secrets.token_urlsafe(32)
    crash_token = secrets.token_urlsafe(32)
    encoded_record_id = quote(record_id, safe="")
    manifest = station / "signature-control-manifest.json"
    ready_file = station / "signature-control-ready.json"
    receipt_path = root / f"signature-recovery-{record_id}.json"
    access_path = root / f"signature-control-access-{record_id}.json"
    if (
        receipt_path.exists()
        or receipt_path.is_symlink()
        or access_path.exists()
        or access_path.is_symlink()
    ):
        raise RuntimeError("signature_recovery_receipt_path_unavailable")
    _write_private_json(
        manifest,
        {
            "record_id": record_id,
            "signature_path": str(signature_path.resolve(strict=True)),
            "signature_base64": base64.b64encode(original_signature).decode("ascii"),
            "signature_sha256": signature_sha256,
            "signature_mode": original_mode,
            "damage_token": token,
            "crash_token": crash_token,
        },
    )

    def read_blob_receipt() -> tuple[str, int]:
        buffer = io.BytesIO()
        receipt = store.copy_member_to(record_ref, "blob", buffer)
        return receipt.sha256, receipt.byte_size

    controller = subprocess.Popen(  # noqa: S603 - fixed interpreter and fixture script
        [
            sys.executable,
            str(Path(__file__).with_name("control_public_verification_signature.py")),
            "--manifest",
            str(manifest),
            "--port",
            "0",
            "--parent-pid",
            str(os.getpid()),
            "--ready-file",
            str(ready_file),
        ],
        cwd=Path.cwd(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    supervisor = _SignatureRecoverySupervisor(
        controller,
        signature_path,
        original_signature,
        original_mode,
        receipt_path,
        read_blob_receipt,
        record_blob_receipt.sha256,
        record_blob_receipt.byte_size,
    )
    supervisor.start()
    try:
        deadline = time.monotonic() + 10
        while not ready_file.exists():
            if controller.poll() is not None:
                raise RuntimeError("signature_control_process_failed_to_start")
            if time.monotonic() >= deadline:
                raise RuntimeError("signature_control_process_readiness_timeout")
            time.sleep(0.05)
        ready = json.loads(ready_file.read_text(encoding="utf-8"))
        controller_port = int(ready["port"])
        if not 0 < controller_port < 65536:
            raise RuntimeError("signature_control_process_port_invalid")
        metadata = {
            "record_id": record_id,
            "title": title,
            "record_blob_sha256": record_blob_receipt.sha256,
            "record_blob_byte_size": record_blob_receipt.byte_size,
            "record_signature_sha256": signature_sha256,
            "record_signature_byte_size": len(original_signature),
            "record_signature_mode": original_mode,
            "fixture_registered_routes": registered_routes,
            "fixture_app_test_routes": test_routes,
            "fixture_openapi_test_paths": openapi_test_paths,
        }
        _write_private_json(root / "metadata.json", metadata)
        _write_private_json(
            access_path,
            {
                "record_id": record_id,
                "control_url": (
                    f"http://127.0.0.1:{controller_port}/signature/{encoded_record_id}"
                ),
                "damage_token": token,
                "crash_token": crash_token,
            },
        )
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    finally:
        if controller.poll() is None:
            controller.terminate()
        try:
            controller.wait(timeout=3)
        except subprocess.TimeoutExpired:
            controller.kill()
            controller.wait(timeout=3)
        supervisor.restore(controller.returncode)
        supervisor.join(timeout=1)


if __name__ == "__main__":
    main()
