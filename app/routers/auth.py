"""User sign-in surface. The API verifies tokens everywhere else (app/auth.py); this router only tells a client HOW to
sign in and, with the development provider, performs the login. Who issues tokens is pluggable: app/identity.py."""
import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import Field

from ..auth import Principal, require_auth
from ..clientip import client_ip
from ..config import Settings, get_settings
from ..entitlements import entitlement_for
from ..errors import ApiError
from ..identity import get_provider, issue_token
from ..ratelimit import auth_failure_allowed, quota_status, rate_limit
from ..revocation import get_revocation_store
from ..schemas.base import CamelModel

router = APIRouter(prefix="/v1/auth", tags=["auth"])

Credential = Annotated[str, Field(min_length=1, max_length=128)]


class AuthConfig(CamelModel):
    provider: Literal["none", "local"]  # 'local' = this API logs you in (dev); 'none' = external identity service
    login_available: bool  # POST /v1/auth/login works
    login_required: bool  # service endpoints (BOM, nesting, assembly...) need a signed-in user


class LoginRequest(CamelModel):
    username: Credential
    password: Credential


class SessionUser(CamelModel):
    id: str
    name: str


class LoginResponse(CamelModel):
    access_token: str
    token_type: Literal["Bearer"] = "Bearer"
    expires_in: int
    user: SessionUser


class QuotaStatus(CamelModel):
    feature: str
    limit: int
    remaining: int
    resets_in_s: int


class Me(CamelModel):
    id: str
    kind: Literal["anonymous", "api_key", "user"]
    plan: str | None = None  # None while ENTITLEMENTS_ENABLED is off
    roles: list[str] = []
    features: list[str] = []
    quotas: list[QuotaStatus] = []  # daily quotas of the plan with what is left today


@router.get("/config", response_model=AuthConfig)
def auth_config(_: None = Depends(rate_limit), settings: Settings = Depends(get_settings)) -> AuthConfig:
    provider = settings.auth_provider.strip().lower()
    return AuthConfig(provider="local" if provider == "local" else "none", login_available=provider == "local",
                      login_required=settings.user_auth_required)


@router.post("/login", response_model=LoginResponse, summary="Development login (AUTH_PROVIDER=local)")
def login(req: LoginRequest, request: Request, _: None = Depends(rate_limit),
          settings: Settings = Depends(get_settings)) -> LoginResponse:
    provider = get_provider(settings)
    if provider is None:
        raise ApiError(404, "login_unavailable", "This API does not log users in; use the identity service")
    identity = provider.authenticate(req.username, req.password)
    if identity is None:
        request.state.auth_error = "invalid_credentials"
        if not auth_failure_allowed(client_ip(request, settings), settings.auth_fail_limit):
            raise ApiError(429, "rate_limited", "Too many failed authentication attempts",
                           headers={"Retry-After": "60"})
        raise ApiError(401, "invalid_credentials", "Wrong username or password")  # never says which one
    token, ttl = issue_token(identity, settings)
    request.state.principal = Principal("user", identity.sub)
    return LoginResponse(access_token=token, expires_in=ttl, user=SessionUser(id=identity.sub, name=identity.name))


@router.get("/me", response_model=Me, summary="Who the API thinks you are (also validates a stored session)")
def me(principal: Principal = Depends(require_auth), _: None = Depends(rate_limit),
       settings: Settings = Depends(get_settings)) -> Me:
    out = Me(id=principal.id, kind=principal.kind, roles=list(principal.roles))
    if settings.entitlements_enabled and principal.kind == "user":
        ent = entitlement_for(principal, settings)
        out.plan = ent.plan.name
        out.features = sorted(ent.plan.features)
        out.quotas = [QuotaStatus(feature=f, limit=lim, remaining=rem, resets_in_s=reset)
                      for f, spec in sorted(ent.plan.quotas.items())
                      for lim, rem, reset in [quota_status(spec, f, principal.label)]]
    return out


@router.post("/logout", status_code=204, summary="End this session on the server (the token stops working now)")
def logout(principal: Principal = Depends(require_auth), settings: Settings = Depends(get_settings)) -> Response:
    if principal.kind == "user":
        store = get_revocation_store(settings.revocation_store)
        try:
            if principal.jti and principal.exp:
                store.revoke_token(principal.jti, principal.exp)
            else:  # a token without an id (external service): end every session of this user issued until now
                store.revoke_user(principal.id, int(time.time()))
        except Exception as exc:  # noqa: BLE001
            raise ApiError(503, "auth_unavailable", "Could not end the session; retry shortly",
                           headers={"Retry-After": "5"}) from exc
    return Response(status_code=204)
