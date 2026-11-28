"""WHO ISSUES TOKENS. The API verifies JWTs (app/auth.py); this module is the ONLY place that knows how a person
proves who they are, so a real identity service (Supabase, Auth0, Keycloak...) replaces it without touching the rest:

- AUTH_PROVIDER=none   : nothing here runs. The identity service issues the tokens, the API verifies them with
                         JWT_PUBLIC_KEY (+ JWT_ISSUER / JWT_AUDIENCE) and the client signs in against that service.
- AUTH_PROVIDER=local  : LocalProvider (development only): usernames / passwords from LOCAL_USERS, tokens signed
                         with JWT_SECRET. Refused at startup when ENV=production.

To add a provider: implement `IdentityProvider.authenticate` (username + password -> Identity or None), register it in
`get_provider`. Tokens must carry `sub` and `exp`; the display name is the optional `name` claim.
"""
from __future__ import annotations

import hmac
import time
import uuid
from dataclasses import dataclass
from typing import Protocol

import jwt

from .config import Settings


@dataclass(frozen=True)
class Identity:
    sub: str  # stable user id, becomes the JWT `sub` (and the rate-limit / log principal)
    name: str  # display name
    plan: str | None = None  # becomes the plan claim (what the plan includes: app/entitlements.py)
    roles: tuple[str, ...] = ()  # becomes the roles claim


class IdentityProvider(Protocol):
    name: str

    def authenticate(self, username: str, password: str) -> Identity | None: ...


class LocalProvider:
    """Development users from LOCAL_USERS. Constant-time against EVERY user (no early exit on a match)."""

    name = "local"

    def __init__(self, users: dict[str, str],
                 profiles: dict[str, tuple[str | None, tuple[str, ...]]] | None = None) -> None:
        self._users = users
        self._profiles = profiles or {}

    def authenticate(self, username: str, password: str) -> Identity | None:
        matched: str | None = None
        for user, secret in self._users.items():
            same_user = hmac.compare_digest(username.encode(), user.encode())
            same_pwd = hmac.compare_digest(password.encode(), secret.encode())
            if same_user and same_pwd:
                matched = user
        if matched is None:
            if not self._users:
                hmac.compare_digest(password.encode(), b"x")  # same work when nothing is configured
            return None
        plan, roles = self._profiles.get(matched, (None, ()))
        return Identity(sub=f"local:{matched}", name=matched, plan=plan, roles=roles)


def get_provider(settings: Settings) -> IdentityProvider | None:
    if settings.auth_provider.strip().lower() == "local":
        return LocalProvider(settings.local_user_map, settings.local_user_profiles)
    return None


def issue_token(identity: Identity, settings: Settings) -> tuple[str, int]:
    """HS256 token for the local provider: (token, expires_in seconds)."""
    now = int(time.time())
    ttl = max(60, settings.token_ttl_s)
    claims: dict[str, object] = {"sub": identity.sub, "name": identity.name, "iat": now, "exp": now + ttl,
                                 "jti": uuid.uuid4().hex}
    if identity.plan:
        claims[settings.jwt_plan_claim] = identity.plan
    if identity.roles:
        claims[settings.jwt_roles_claim] = list(identity.roles)
    if settings.jwt_audience:
        claims["aud"] = settings.jwt_audience
    if settings.jwt_issuer:
        claims["iss"] = settings.jwt_issuer
    return jwt.encode(claims, settings.jwt_secret, algorithm="HS256"), ttl
