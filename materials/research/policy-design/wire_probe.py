"""Forward only synthetic local offer lists directly to the installed dashboard parser."""
from pathlib import Path
import json
import subprocess
import pytest
from fastapi.testclient import TestClient

parse = r"""
import {createServer} from "vite";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
const input = JSON.parse(readFileSync(0, "utf8"));
const v = await createServer({configFile: false, appType:"custom",server:{middlewareMode:true,watch:null,hmr:false},
    resolve:{alias:{"@":process.cwd()+"/src"}},optimizeDeps:{noDiscovery:true},logLevel:"error"});
try {
 const api = await v.ssrLoadModule("/src/features/runs/api/acquisitionRouteValidators.ts");
 const ui = await v.ssrLoadModule("/src/features/runs/domain/acquisitionRoutePresentation.ts");
 let rows = 0;
 assert.deepEqual(input.map(packet => packet.routes.length), [2,2]);
 for(const [i,p] of input.entries()) {
   const list = api.acquisitionRouteListResponseSchema.parse(p);
   for(const route of list.routes) {
     assert(api.isAcquisitionOffer(route));
     const view=ui.presentRunAcquisitionRoute(route);
     assert.equal(view.actionEligible, i===1);
     assert.equal(view.costEstablished, true);
     assert.equal(view.qualification.status,"not_established");
     rows+=1;
   }
 }
 console.log("WIRE", rows, "missing slots withheld, configured offer review available, no qualification");
} finally { await v.close(); }
"""
responses = []
original = TestClient.get
def capture(client, url, *args, **kwargs):
    response = original(client,url,*args,**kwargs)
    if url.endswith("/acquisition-routes") and response.status_code == 200:
        responses.append(response.json())
    return response

TestClient.get = capture
try:
    code = pytest.main(["--import-mode=importlib", "-o", "addopts=", "-o", "tmp_path_retention_policy=none",
        "-p", "no:cacheprovider","--disable-warnings","--tb=short","-q",
        "tests/unit/runtime/http/test_acquisitions.py::test_configured_ordinary_offers_keep_signed_acceptance_after_expiry"])
finally:
    TestClient.get = original
if code:
    raise SystemExit(code)
assert all(x['run_id']=='run-ordinary-signed-offers' for x in responses)
subprocess.run(["node","--input-type=module","-e",parse], cwd=Path.cwd()/"apps/runtime-dashboard",
               input=json.dumps(responses), text=True, check=True)
