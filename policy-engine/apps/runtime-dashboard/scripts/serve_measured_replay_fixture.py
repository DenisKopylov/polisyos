"""Run a local browser submission against the measured-candidate HTTP fixture.

From policy-engine with .:src:tests on PYTHONPATH, start this script. In
apps/runtime-dashboard, leave VITE_RUNTIME_API_URL unset and use Vite's
same-origin /api proxy. With the default ports run:

    export RUNTIME_API_URL=http://127.0.0.1:18761 VITE_DISABLE_RUNS_LIVE=true
    corepack pnpm exec vite --host 127.0.0.1 --port 15761 --strictPort

Open the printed composer URL, choose Qwen3-235B (Gonka), set one iteration,
apply the measured choice and launch once. The loopback server stays open while
the browser waits for the accepted job. The fixture checks its fresh
receipt, paper and source withdrawal through the HTTP test. All identities,
measurements and model calls are synthetic. Dispatch runs inside this process.
With --require-report, open Audit report on the new run. The fixture waits
for the new Core paper request before checking withdrawal. Stop Vite afterward.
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
    from collections.abc import Callable

    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from polisyos.runtime.http.services.control_plane_store import ControlJobRecord

_LAUNCH = "/api/v1/control/runs/nl"


async def _serve(
    app: ASGIApp,
    headers: dict[str, str],
    run_id: str,
    pins: dict[str, str],
    *,
    dispatch: Callable[[str], ControlJobRecord],
    api_port: int,
    ui_port: int,
    require_report: bool,
) -> ControlJobRecord:
    origin = f"http://127.0.0.1:{ui_port}"
    accepted: asyncio.Future[tuple[str, str]] = asyncio.get_running_loop().create_future()
    reads: set[str] = set()
    papers: set[str] = set()
    polled = asyncio.Event()
    opened = asyncio.Event()
    job_path = alias_path = ""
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
                    if path == job_path:
                        polled.set()
                    if path == alias_path:
                        opened.set()
                    if (
                        require_report
                        and path.startswith("/api/v1/runs/")
                        and path.endswith("/paper")
                    ):
                        papers.add(path)
                    if path == paper:
                        reads.add("paper")
                    if path.startswith(f"{_LAUNCH}/framing/"):
                        reads.add("framing")
            elif message["type"] == "http.response.body" and (
                (launch and status == 200) or (status == 403 and path.startswith("/api/v1/runs/R_"))
            ):
                body.extend(message.get("body", b""))
            await send(message)

        await app(bound, receive, observe)
        if status == 403 and body and path.startswith("/api/v1/runs/R_"):
            error = json.loads(gzip.decompress(body) if encoding == "gzip" else bytes(body))
            sys.stdout.write(f"Run denial: {error.get('code')}" + "\n")
        if launch and status == 200 and not accepted.done():
            try:
                if encoding not in ("gzip", "identity", ""):
                    raise ValueError("unexpected content encoding for browser receipt")
                payload = gzip.decompress(body) if encoding == "gzip" else bytes(body)
                receipt = json.loads(payload)
                accepted.set_result((str(receipt["job_id"]), str(receipt["run_id"])))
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
            job_id, alias = accepted.result()
            if reads != {"paper", "framing"}:
                raise RuntimeError("browser did not read the measured report and framing")
            job_path = f"/api/v1/control/jobs/{job_id}"
            alias_path = f"/api/v1/runs/{alias}"
            await asyncio.wait_for(polled.wait(), timeout=24)
            # Give an interactive browser time to observe the actual queue.
            await asyncio.sleep(12)
            result = await asyncio.to_thread(dispatch, job_id)
            if result.state != "completed" or result.run_id != alias:
                raise RuntimeError("browser job did not complete under its accepted alias")
            await asyncio.wait_for(opened.wait(), timeout=30)
            if require_report:
                successor = result.progress["core_run_id"]
                if not successor or successor == run_id:
                    raise RuntimeError("expected a distinct successor Core result")
                async with asyncio.timeout(60):
                    while f"/api/v1/runs/{successor}/paper" not in papers:
                        await asyncio.sleep(0.1)
                sys.stdout.write("Browser requested the successor Core paper.\n")
            await asyncio.sleep(8)
            return result
    finally:
        server.should_exit = True
        await serving


def main() -> None:
    """Serve only an isolated simulated run on loopback, then check its successor."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-port", type=int, default=18761)
    parser.add_argument("--ui-port", type=int, default=15761)
    parser.add_argument("--require-report", action="store_true")
    args = parser.parse_args()

    def browser(
        app: ASGIApp,
        headers: dict[str, str],
        run_id: str,
        pins: dict[str, str],
        dispatch: Callable[[str], ControlJobRecord],
    ) -> ControlJobRecord:
        return asyncio.run(
            _serve(
                app,
                headers,
                run_id,
                pins,
                dispatch=dispatch,
                api_port=args.api_port,
                ui_port=args.ui_port,
                require_report=args.require_report,
            )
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
