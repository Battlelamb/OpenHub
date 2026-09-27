"""Pi Hub v2: a narrow machine credential boundary and existing admin UI."""

from typing import Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from ..auth.api_keys import APIKeyManager
from ..auth.dependencies import CurrentAdmin, get_optional_current_agent
from ..database.connection import get_database
from ..config import get_settings
from ..limiter import limiter
from ..logging import get_logger
from ..models.pi_hub import PairingStart, Redeem, TaskSubmit, Consent, Completion, TaskReview
from ..services.pi_hub_service import PiHubService
from ..services.pi_profile_catalog import PiProfileCatalog

logger = get_logger(__name__)


class PiRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def bounded(request):
            try:
                settings = get_settings()
                local = (
                    settings.pi_hub_allow_loopback
                    and request.url.hostname in ("127.0.0.1", "localhost", "::1")
                    and request.client
                    and request.client.host in ("127.0.0.1", "::1")
                )
                # Uvicorn's trusted proxy handling sets scheme for the existing
                # HTTPS edge. Never trust an arbitrary forwarded header here.
                if request.url.scheme != "https" and not local:
                    raise HTTPException(
                        400, "Pi Hub requires HTTPS (or explicit loopback mode)"
                    )
                if request.method == "POST":
                    chunks = []
                    size = 0
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size > 262144:
                            raise HTTPException(413, "Pi Hub JSON body too large")
                        chunks.append(chunk)
                    request._body = b"".join(chunks)
                    if (
                        size
                        and request.headers.get("content-type", "")
                        .split(";")[0]
                        .lower()
                        != "application/json"
                    ):
                        raise HTTPException(415, "Use application/json")
                response = await handler(request)
                response.headers["Cache-Control"] = "no-store"
                response.headers["Referrer-Policy"] = "no-referrer"
                return response
            except RequestValidationError:
                raise HTTPException(422, "Invalid Pi Hub request") from None
            except HTTPException:
                raise
            except Exception as exc:
                # DB/transport errors can contain values. Never log or echo them.
                logger.error(
                    "pi_hub_operation_uncertain", error_type=type(exc).__name__
                )
                raise HTTPException(
                    503, "Pi Hub operation uncertain; check state before retrying"
                ) from None

        return bounded


router = APIRouter(prefix="/v1/pi-hub", tags=["pi-hub"], route_class=PiRoute)


def service(db=Depends(get_database)):
    return PiHubService(db)


def require_device(x_api_key: Optional[str] = Header(None), db=Depends(get_database)):
    info = APIKeyManager(db).validate_api_key(
        x_api_key or "", required_scope="pi:device"
    )
    if not info or info["key_type"] != "pi_device" or info["scopes"] != ["pi:device"]:
        raise HTTPException(401, "A paired Pi device key is required")
    identity = {**info["metadata"], "key_id": info["key_id"]}
    PiHubService(db).device(identity)
    return identity


async def task_reader(
    x_api_key: Optional[str] = Header(None),
    db=Depends(get_database),
    principal=Depends(get_optional_current_agent),
):
    if x_api_key:
        return require_device(x_api_key, db), False
    if principal and principal.role == "admin":
        return None, True
    raise HTTPException(401, "A paired device or admin session is required")


@router.get("/info")
def info(svc=Depends(service)):
    return svc.info()


@router.post("/pairings")
@limiter.limit("10/minute")
def start_pairing(body: PairingStart, request: Request, svc=Depends(service)):
    return svc.start_pairing(body, request.client.host if request.client else "unknown")


@router.post("/pairings/{request_id}/redeem")
@limiter.limit("60/minute")
def redeem(request_id: str, body: Redeem, request: Request, svc=Depends(service)):
    return svc.redeem(request_id, body.verifier)


@router.get("/admin/pairings/{request_id}")
def pairing_details(request_id: str, admin: CurrentAdmin, svc=Depends(service)):
    return svc.pairing_details(request_id)


@router.post("/admin/pairings/{request_id}/approve")
def approve(request_id: str, admin: CurrentAdmin, svc=Depends(service)):
    return svc.decide_pairing(request_id, "approve", admin.agent_id)


@router.post("/admin/pairings/{request_id}/deny")
def deny(request_id: str, admin: CurrentAdmin, svc=Depends(service)):
    return svc.decide_pairing(request_id, "deny", admin.agent_id)


@router.post("/admin/pairings/{request_id}/revoke")
def revoke_pairing(request_id: str, admin: CurrentAdmin, svc=Depends(service)):
    return svc.decide_pairing(request_id, "revoke", admin.agent_id)


@router.get("/admin/devices")
def admin_devices(admin: CurrentAdmin, svc=Depends(service)):
    return {"devices": svc.devices()}


@router.post("/admin/devices/{device_id}/revoke")
def admin_revoke(device_id: str, admin: CurrentAdmin, svc=Depends(service)):
    return svc.revoke(device_id, admin.agent_id)


@router.get("/me")
def me(identity=Depends(require_device), svc=Depends(service)):
    return {
        "device": svc.device(identity),
        "lease_ttl_seconds": svc.settings.task_lease_ttl_sec,
    }


@router.get("/devices")
def devices(identity=Depends(require_device), svc=Depends(service)):
    svc.device(identity)
    return {"devices": svc.devices()}


@router.post("/disconnect")
def disconnect(identity=Depends(require_device), svc=Depends(service)):
    return svc.revoke(identity["device_id"], identity["device_id"], identity)


@router.get("/profiles")
def profiles(identity=Depends(require_device), svc=Depends(service)):
    svc.device(identity)
    return {"profiles": PiProfileCatalog(svc.settings.pi_hub_profile_repo).catalog()}


@router.get("/profiles/{name}/{revision}")
def profile(
    name: str, revision: str, identity=Depends(require_device), svc=Depends(service)
):
    svc.device(identity)
    return PiProfileCatalog(svc.settings.pi_hub_profile_repo).manifest(name, revision)


@router.post("/tasks")
def submit(body: TaskSubmit, identity=Depends(require_device), svc=Depends(service)):
    return svc.submit(identity, body)


@router.get("/tasks/by-request/{request_id}")
def by_request(request_id: str, identity=Depends(require_device), svc=Depends(service)):
    return svc.by_request(identity, request_id)


@router.get("/tasks")
def tasks(identity=Depends(require_device), svc=Depends(service)):
    return {"tasks": svc.list_tasks(identity)}


@router.get("/tasks/{task_id}")
def task(task_id: str, principal=Depends(task_reader), svc=Depends(service)):
    return svc.get_task(task_id, *principal)


@router.post("/admin/tasks/{task_id}/approve")
def approve_task(task_id: str, body: TaskReview, admin: CurrentAdmin, svc=Depends(service)):
    return svc.approve_task(task_id, body.review_sha256, admin)


@router.post("/tasks/{task_id}/claim")
def claim(
    task_id: str, body: Consent, identity=Depends(require_device), svc=Depends(service)
):
    return svc.transition(identity, task_id, "claim", consent=body.consent_sha256)


@router.post("/tasks/{task_id}/start")
def start(
    task_id: str, body: Consent, identity=Depends(require_device), svc=Depends(service)
):
    return svc.transition(identity, task_id, "start", consent=body.consent_sha256)


@router.post("/tasks/{task_id}/complete")
def complete(
    task_id: str,
    body: Completion,
    identity=Depends(require_device),
    svc=Depends(service),
):
    return svc.transition(
        identity, task_id, "complete", result=body.result.model_dump()
    )


@router.post("/tasks/{task_id}/fail")
def fail(task_id: str, identity=Depends(require_device), svc=Depends(service)):
    return svc.transition(identity, task_id, "fail")


@router.post("/tasks/{task_id}/cancel")
def cancel(task_id: str, identity=Depends(require_device), svc=Depends(service)):
    return svc.transition(identity, task_id, "cancel")
