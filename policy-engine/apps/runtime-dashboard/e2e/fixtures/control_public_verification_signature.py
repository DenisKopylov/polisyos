"""Control one isolated verification-signature fixture over loopback."""

from __future__ import annotations

import argparse
import atexit
import base64
import hashlib
import hmac
import json
import os
import signal
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import quote, urlsplit


def _atomic_write(path: Path, data: bytes, mode: int) -> None:
    """Replace one manifest-pinned fixture file with exact bytes."""
    import tempfile

    descriptor, temporary_name = tempfile.mkstemp(prefix=".signature-fixture-", dir=path.parent)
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


def _pid_alive(pid: int) -> bool:
    """Return whether the fixture supervisor process still exists."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _load_manifest(path: Path) -> dict[str, object]:
    """Read a private fixture manifest with a single file target."""
    if path.is_symlink() or path.stat().st_nlink != 1:
        raise RuntimeError("signature_fixture_manifest_not_private")
    if path.stat().st_mode & 0o077:
        raise RuntimeError("signature_fixture_manifest_permissions")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError("signature_fixture_manifest_invalid")
    return payload


def main() -> None:
    """Serve one authenticated mutation for one generated fixture artifact."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--ready-file", type=Path, required=True)
    args = parser.parse_args()

    manifest = _load_manifest(args.manifest.absolute())
    record_id = str(manifest["record_id"])
    target_path = Path(str(manifest["signature_path"]))
    if target_path.is_symlink() or target_path.stat().st_nlink != 1:
        raise RuntimeError("signature_fixture_target_not_private")
    if target_path.parent.resolve(strict=True) != target_path.parent:
        raise RuntimeError("signature_fixture_target_parent_invalid")
    target = target_path.resolve(strict=True)
    original = base64.b64decode(str(manifest["signature_base64"]), validate=True)
    original_sha256 = str(manifest["signature_sha256"])
    original_mode = int(manifest["signature_mode"])
    damage_token = str(manifest["damage_token"])
    crash_token = str(manifest["crash_token"])
    if hashlib.sha256(original).hexdigest() != original_sha256:
        raise RuntimeError("signature_fixture_target_identity_invalid")

    state_lock = threading.RLock()
    state = {
        "damage_consumed": False,
        "crash_consumed": False,
        "restored": False,
    }
    stop_watcher = threading.Event()
    server: HTTPServer

    def restore() -> None:
        """Restore the pinned signature bytes and original mode once."""
        with state_lock:
            if state["restored"]:
                return
            _atomic_write(target, original, original_mode)
            state["restored"] = True

    def parent_watcher() -> None:
        while not stop_watcher.wait(0.2):
            if os.getppid() != args.parent_pid or not _pid_alive(args.parent_pid):
                restore()
                server.shutdown()
                return

    class Handler(BaseHTTPRequestHandler):
        server_version = "PolicyOS-Test-Fixture"
        sys_version = ""

        def log_message(self, _format: str, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            base_path = f"/signature/{quote(record_id, safe='')}"
            request_path = urlsplit(self.path).path
            loopback = self.client_address[0] == "127.0.0.1"
            try:
                content_length = int(self.headers.get("content-length", "0"))
            except ValueError:
                content_length = -1
            if not loopback or content_length != 0:
                self.send_error(404)
                return

            if request_path == base_path + "/damage":
                token_matches = hmac.compare_digest(
                    self.headers.get("x-policyos-fixture-token", ""),
                    damage_token,
                )
                if not token_matches:
                    self.send_error(404)
                    return
                with state_lock:
                    if state["damage_consumed"]:
                        self.send_error(409)
                        return
                    current = target.read_bytes()
                    if hashlib.sha256(current).hexdigest() != original_sha256:
                        self.send_error(409)
                        return
                    damaged = json.loads(original)
                    signature_hex = damaged.get("signature_hex")
                    if not isinstance(signature_hex, str) or not signature_hex:
                        self.send_error(409)
                        return
                    damaged["signature_hex"] = "00" * (len(signature_hex) // 2)
                    replacement = json.dumps(
                        damaged,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                    _atomic_write(target, replacement, 0o600)
                    state["damage_consumed"] = True
                self._send_json(
                    {
                        "ok": True,
                        "action": "damage",
                        "record_id": record_id,
                        "signature_sha256_before": original_sha256,
                        "signature_byte_size_before": len(original),
                        "signature_sha256_after": hashlib.sha256(replacement).hexdigest(),
                        "signature_byte_size_after": len(replacement),
                    }
                )
                return

            if request_path == base_path + "/crash":
                token_matches = hmac.compare_digest(
                    self.headers.get("x-policyos-fixture-crash-token", ""),
                    crash_token,
                )
                if not token_matches:
                    self.send_error(404)
                    return
                with state_lock:
                    if not state["damage_consumed"] or state["crash_consumed"]:
                        self.send_error(409)
                        return
                    state["crash_consumed"] = True
                self._send_json(
                    {
                        "ok": True,
                        "action": "crash",
                        "record_id": record_id,
                    }
                )
                self.wfile.flush()
                os._exit(23)

            self.send_error(404)

        def _send_json(self, payload: dict[str, object]) -> None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", args.port), Handler)
    atexit.register(restore)
    watcher = threading.Thread(target=parent_watcher, name="fixture-parent-watch", daemon=True)
    watcher.start()

    def handle_shutdown(_signum: int, _frame: object) -> None:
        restore()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, handle_shutdown)
    signal.signal(signal.SIGINT, handle_shutdown)
    ready = {"port": server.server_address[1]}
    temporary_ready = args.ready_file.with_name(args.ready_file.name + ".tmp")
    if temporary_ready.exists() or temporary_ready.is_symlink():
        raise RuntimeError("signature_control_ready_path_unavailable")
    temporary_ready.write_text(json.dumps(ready), encoding="utf-8")
    temporary_ready.chmod(0o600)
    os.replace(temporary_ready, args.ready_file)
    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        stop_watcher.set()
        restore()
        server.server_close()
        watcher.join(timeout=1)


if __name__ == "__main__":
    main()
