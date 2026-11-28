"""Administration. Needs the `admin` ROLE in the signed token (never granted by default: no token, no role)."""
import logging
import time
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Response

from ..auth import Principal, require_auth
from ..config import Settings, get_settings
from ..entitlements import require_role
from ..errors import ApiError
from ..logs import log_event
from ..ratelimit import rate_limit
from ..revocation import get_revocation_store

_admin_only = require_role("admin")
router = APIRouter(prefix="/v1/admin", tags=["admin"], dependencies=[Depends(require_auth), Depends(rate_limit)])


@router.post("/users/{sub}/revoke", status_code=204,
             summary="End every session of a user (tokens issued up to now stop working)")
def revoke_user(sub: Annotated[str, Path(min_length=1, max_length=128)],
                admin: Principal = Depends(_admin_only),
                settings: Settings = Depends(get_settings)) -> Response:
    try:
        get_revocation_store(settings.revocation_store).revoke_user(sub, int(time.time()))
    except Exception as exc:  # noqa: BLE001
        raise ApiError(503, "auth_unavailable", "Could not revoke; retry shortly",
                       headers={"Retry-After": "5"}) from exc
    log_event("admin_revoke_user", logging.WARNING, actor=admin.label, target=sub)  # audit trail
    return Response(status_code=204)
