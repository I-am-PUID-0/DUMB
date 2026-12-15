"""Authenticated, scoped edits of existing controller-managed service policies."""

from fastapi import APIRouter, Depends, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from utils.config_loader import CONFIG_MANAGER
from utils.dependencies import get_optional_current_user, get_updater
from utils.service_policies import ServicePolicies, ServicePolicyError


class ServicePolicyRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request):
            try:
                if request.method == "PATCH":
                    chunks, length = [], 0
                    async for chunk in request.stream():
                        length += len(chunk)
                        if length > 32768:
                            raise HTTPException(413, "The policy request is too large.")
                        chunks.append(chunk)
                    request._body = b"".join(chunks)
                response = await original(request)
            except RequestValidationError:
                response = JSONResponse(
                    status_code=422,
                    content={"detail": "Check the service policy request fields."},
                )
            except HTTPException as error:
                response = JSONResponse(
                    status_code=error.status_code,
                    content={"detail": error.detail},
                    headers=error.headers,
                )
            response.headers["Cache-Control"] = "no-store, private"
            response.headers["Vary"] = "Authorization, Cookie"
            return response

        return handle


service_policies_router = APIRouter(route_class=ServicePolicyRoute)


class ServicePolicyPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    persist: bool = Field(..., strict=True)
    process_name: str | None = Field(None, strict=True, min_length=1, max_length=512)
    expected_revision: str | None = Field(None, strict=True, pattern=r"^[a-f0-9]{64}$")
    changes: dict | None = None
    expected_defaults_revision: str | None = Field(
        None, strict=True, pattern=r"^[a-f0-9]{64}$"
    )
    defaults: dict | None = None


def get_service_policies(updater=Depends(get_updater)):
    return ServicePolicies(CONFIG_MANAGER, updater)


@service_policies_router.get("/service-policies")
def get_policies(
    policies=Depends(get_service_policies),
    current_user=Depends(get_optional_current_user),
):
    try:
        return policies.get()
    except ServicePolicyError as error:
        raise HTTPException(error.status_code, str(error)) from None


@service_policies_router.patch("/service-policies")
def patch_policies(
    request: ServicePolicyPatch,
    policies=Depends(get_service_policies),
    current_user=Depends(get_optional_current_user),
):
    try:
        return policies.patch(request.model_dump(exclude_unset=True))
    except ServicePolicyError as error:
        raise HTTPException(error.status_code, str(error)) from None
