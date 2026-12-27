"""Run a local browser submission against the measured-candidate HTTP fixture.

From policy-engine with .:src:tests on PYTHONPATH, start this script. In
apps/runtime-dashboard, leave VITE_RUNTIME_API_URL unset and use Vite's
same-origin /api proxy. With the default ports run:

    export RUNTIME_API_URL=http://127.0.0.1:18761 VITE_DISABLE_RUNS_LIVE=true
    corepack pnpm exec vite --host 127.0.0.1 --port 15761 --strictPort

Open the printed composer URL, choose Qwen3-235B (Gonka), set one iteration,
apply the measured choice and launch once. The loopback server stops after
acceptance. The fixture dispatches the job in-process and checks the fresh
receipt, paper and source withdrawal through the HTTP test. All identities,
measurements and model calls are synthetic. Stop Vite after the check.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import pytest
import uvicorn
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import Response

from tests.integration.runtime.http.test_nl_measured_candidate import (
    exercise_measured_capacity_candidate,
)

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

_LAUNCH = "/api/v1/control/runs/nl"


async def _serve(
    app: ASGIApp,
    headers: dict[str, str],
    run_id: str,
    pins: dict[str, str],
    *,
    api_port: int,
    ui_port: int,
) -> str:
    origin = f"http://127.0.0.1:{ui_port}"
    accepted: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    reads: set[str] = set()
    paper = f"/api/v1/runs/{run_id}/paper"

    async def session(scope: Scope, receive: Receive, send: Send) -> None:
        # The TestClient already owns the lifespan. Keep the synthetic session
        # in memory and pass requests through Runtime's real JWT and Rego checks.
        path = scope["path"]
        method = scope["method"]
        launch = method == "POST" and path == _LAUNCH
        incoming = Headers(scope=scope)
        if (
            incoming.get("host") != f"127.0.0.1:{api_port}"
            or incoming.get("origin", origin) != origin
            or incoming.get("sec-fetch-site", "same-origin") != "same-origin"
            or not (method == "GET" or (launch and incoming.get("origin") == origin))
        ):
            await Response(status_code=403)(scope, receive, send)
            return
        bound = {**scope, "headers": list(scope["headers"])}
        outgoing = MutableHeaders(scope=bound)
        outgoing.setdefault("Authorization", headers["Authorization"])
        outgoing.setdefault("X-Tenant-ID", headers["X-Tenant-ID"])
        status = 0
        encoding = ""
        body = bytearray()

        async def observe(message: Message) -> None:
            nonlocal status, encoding
            if message["type"] == "http.response.start":
                status = message["status"]
                encoding = Headers(raw=message.get("headers", [])).get("content-encoding", "")
                sys.stdout.write(f"{method} {path} {status}" + "\n")
                if status == 200 and method == "GET":
                    if path == paper:
                        reads.add("paper")
                    if path.startswith(f"{_LAUNCH}/framing/"):
                        reads.add("framing")
            elif message["type"] == "http.response.body" and launch and status == 200:
                body.extend(message.get("body", b""))
            await send(message)

        await app(bound, receive, observe)
        if launch and status == 200 and not accepted.done():
            try:
                if encoding not in ("gzip", "identity", ""):
                    raise ValueError("unexpected content encoding for browser receipt")
                payload = gzip.decompress(body) if encoding == "gzip" else bytes(body)
                receipt = json.loads(payload)
                accepted.set_result(str(receipt["job_id"]))
            except (KeyError, OSError, TypeError, ValueError) as error:
                accepted.set_exception(error)

    server = uvicorn.Server(
        uvicorn.Config(
            session, host="127.0.0.1", port=api_port, lifespan="off", ws="none", access_log=False
        )
    )
    serving = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(300):
            while not server.started:
                if serving.done():
                    await serving
                    raise RuntimeError("measured fixture server did not start")
                await asyncio.sleep(0.05)
            query = urlencode({"mode": "nl", "fromRun": run_id, "reopenMeasured": "1", **pins})
            sys.stdout.write(f"RUNTIME_API_URL=http://127.0.0.1:{api_port}" + "\n")
            sys.stdout.write(f"BROWSER={origin}/compose?{query}" + "\n")
            sys.stdout.flush()
            await asyncio.wait((accepted, serving), return_when=asyncio.FIRST_COMPLETED)
            if not accepted.done():
                raise RuntimeError("browser fixture stopped before acceptance")
            job_id = accepted.result()
            if reads != {"paper", "framing"}:
                raise RuntimeError("browser did not read the measured report and framing")
            return job_id
    finally:
        server.should_exit = True
        await serving


def main() -> None:
    """Serve only an isolated simulated run on loopback, then check its successor."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-port", type=int, default=18761)
    parser.add_argument("--ui-port", type=int, default=15761)
    args = parser.parse_args()

    def browser(app: ASGIApp, headers: dict[str, str], run_id: str, pins: dict[str, str]) -> str:
        return asyncio.run(
            _serve(app, headers, run_id, pins, api_port=args.api_port, ui_port=args.ui_port)
        )

    with (
        tempfile.TemporaryDirectory(prefix="measured-replay-") as root,
        pytest.MonkeyPatch.context() as mp,
    ):
        exercise_measured_capacity_candidate(Path(root), mp, "port_bound", submit_replay=browser)
    sys.stdout.write(
        "Measured replay verified through the worker, candidate paper and source withdrawal." + "\n"
    )


if __name__ == "__main__":
    main()
