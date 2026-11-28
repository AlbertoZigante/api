"""User sign-in surface. The API verifies tokens everywhere else (app/auth.py); this router only tells a client HOW to
sign in and, with the development provider, performs the login. Who issues tokens is pluggable: app/identity.py."""
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import Field

from ..auth import Principal, require_auth
from ..clientip import client_ip
from ..config import Settings, get_settings
from ..errors import ApiError
from ..identity import get_provider, issue_token
from ..ratelimit import auth_failure_allowed, rate_limit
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


class Me(CamelModel):
    id: str
    kind: Literal["anonymous", "api_key", "user"]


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
def me(principal: Principal = Depends(require_auth), _: None = Depends(rate_limit)) -> Me:
    return Me(id=principal.id, kind=principal.kind)
