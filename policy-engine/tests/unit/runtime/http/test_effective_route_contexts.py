"""Check authorization dependencies and paths for nested FastAPI routers."""

from __future__ import annotations

from fastapi import APIRouter, Depends, FastAPI

from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    ResourceBindingSpec,
    get_route_authorization_requirement,
    install_route_authorization_openapi_contract,
    require_action_permission,
)
from polisyos.runtime.http.authz_middleware import AuthzMiddleware
from polisyos.runtime.http.permissions import RuntimePermission


def test_nested_route_match_and_openapi_use_effective_dependencies() -> None:
    leaf = APIRouter()

    @leaf.get("/runs/{run_id:int}")
    def read_run(district_id: int, run_id: int) -> dict[str, int]:
        return {"district_id": district_id, "run_id": run_id}

    districts = APIRouter()
    districts.include_router(leaf, prefix="/districts/{district_id:int}")
    app = FastAPI()
    binding = ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.run",
        path_parameter="run_id",
        path_selector_parameters=("district_id",),
        allow_empty_body=True,
    )
    permissions = {
        "/current": RuntimePermission.RUNS_VIEW,
        "/review": RuntimePermission.RUNS_REVIEW,
    }
    for prefix, permission in permissions.items():
        app.include_router(
            districts,
            prefix=prefix,
            dependencies=[Depends(require_action_permission(permission, binding))],
        )

    install_route_authorization_openapi_contract(app)
    paths = app.openapi()["paths"]
    middleware = AuthzMiddleware(app, runtime_app=app)

    for prefix, permission in permissions.items():
        path = f"{prefix}/districts/{{district_id}}/runs/{{run_id}}"
        operation = paths[path]["get"]
        path_parameters = {
            parameter["name"] for parameter in operation["parameters"] if parameter["in"] == "path"
        }
        assert path_parameters == {"district_id", "run_id"}
        assert operation["x-polisyos-action-permission"] == permission.value
        assert operation["x-polisyos-resource-binding"] == {
            "source": "owned_existing_path",
            "resource_kind": "runtime.run",
            "path_parameter": "run_id",
            "path_selector_parameters": ["district_id"],
            "allow_empty_body": True,
        }

        matched = middleware._match_route(
            {
                "type": "http",
                "method": "GET",
                "path": f"{prefix}/districts/7/runs/42",
                "root_path": "",
            },
            method="GET",
        )
        assert matched is not None
        route, child_scope = matched
        assert route.path_format == path
        assert child_scope["path_params"] == {"district_id": 7, "run_id": 42}
        requirement = get_route_authorization_requirement(route)
        assert requirement.permission is permission
        assert requirement.resource_binding == binding
