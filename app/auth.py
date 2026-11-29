"""AUTHENTICATION: who is calling (beta API key and / or per-user JWT), never what they may do.

Modes (settings.py): nothing configured = open (development); API_KEYS = beta gate (X-API-Key); JWT_* = per-user
bearer tokens. With either configured a request MUST present a valid credential; with both, either one works.
A credential that is PRESENTED and invalid is always a 401 (never a silent fall-through to another method).

Security notes (each has a test in tests/test_auth.py):
- algorithms are an allow-list, one family only, never "none"; the key kind must match the family, so an RS256
  public key can never be used as an HS256 secret (algorithm confusion)
- exp and sub are mandatory; aud / iss are enforced when configured; a little clock leeway only
- keys are compared in constant time; errors never echo token / key contents
- repeated failures from one IP are throttled (429) so the gate cannot be brute-forced
- the principal id used for limits / logs is a hash prefix for API keys (the key itself is never logged)
"""
from __future__ import annotations

import hashlib
import hmac
import logging
from dataclasses import dataclass

import jwt
from fastapi import Depends, Header, Request

from .clientip import client_ip
from .config import Settings, get_settings
from .errors import ApiError
from .logs import log_event
from .ratelimit import auth_failure_allowed
from .revocation import get_revocation_store

SYMMETRIC = frozenset({"HS256", "HS384", "HS512"})
ASYMMETRIC = frozenset({"RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "PS256", "PS384", "PS512", "EdDSA"})
MAX_TOKEN_CHARS = 4096
MIN_HS_SECRET_CHARS = 32


@dataclass(frozen=True)
class Principal:
    kind: str  # "anonymous" | "api_key" | "user"
    id: str  # ip | sha256 prefix of the key | JWT `sub` — never a secret
    plan: str | None = None  # user: the plan claim (app/entitlements.py decides what it includes)
    roles: tuple[str, ...] = ()  # user: the roles claim
    jti: str | None = None  # user: token id (revocation)
    iat: int | None = None
    exp: int | None = None

    @property
    def label(self) -> str:
        return f"{self.kind}:{self.id}"


@dataclass(frozen=True)
class JwtConfig:
    key: str
    algorithms: list[str]


def jwt_config(settings: Settings) -> JwtConfig | None:
    """The validated JWT setup, None when JWT is off. Raises ValueError on an unsafe / inconsistent one."""
    algs = settings.jwt_algorithm_list
    if not settings.jwt_secret and not settings.jwt_public_key:
        return None
    if not algs:
        raise ValueError("JWT_ALGORITHMS is empty")
    if any(a.lower() == "none" for a in algs):
        raise ValueError("JWT_ALGORITHMS must never contain 'none'")
    unknown = [a for a in algs if a not in SYMMETRIC | ASYMMETRIC]
    if unknown:
        raise ValueError(f"unsupported JWT algorithm(s): {', '.join(unknown)}")
    sym, asym = [a for a in algs if a in SYMMETRIC], [a for a in algs if a in ASYMMETRIC]
    if sym and asym:
        raise ValueError("JWT_ALGORITHMS mixes symmetric and asymmetric algorithms (algorithm-confusion risk)")
    if sym:
        if len(settings.jwt_secret) < MIN_HS_SECRET_CHARS:
            raise ValueError(f"JWT_SECRET must be at least {MIN_HS_SECRET_CHARS} characters for {', '.join(sym)}")
        return JwtConfig(settings.jwt_secret, algs)
    if not settings.jwt_public_key:
        raise ValueError(f"JWT_PUBLIC_KEY is required for {', '.join(asym)}")
    return JwtConfig(settings.jwt_public_key, algs)


def validate_settings(settings: Settings) -> None:
    """Fail at startup, not at the first request, when auth is misconfigured. Production must be authenticated."""
    cfg = jwt_config(settings)
    if settings.is_production and not settings.api_key_set and cfg is None:
        raise RuntimeError(
            "ENV=production requires API_KEYS and / or JWT_SECRET / JWT_PUBLIC_KEY (refusing to run open)")
    provider = settings.auth_provider.strip().lower()
    if provider not in ("none", "local"):
        raise RuntimeError(f"AUTH_PROVIDER must be 'none' or 'local', got {settings.auth_provider!r}")
    if provider == "local":
        if settings.is_production:
            raise RuntimeError("AUTH_PROVIDER=local is for development only (refusing to run it with ENV=production)")
        if cfg is None or settings.jwt_algorithm_list != ["HS256"] or not settings.jwt_secret:
            raise RuntimeError("AUTH_PROVIDER=local needs JWT_SECRET (>= 32 chars) and JWT_ALGORITHMS=HS256")
        if not settings.local_user_map:
            raise RuntimeError("AUTH_PROVIDER=local needs LOCAL_USERS (\"name:password[:plan[:role+role]],...\")")
        if "." in settings.jwt_plan_claim or "." in settings.jwt_roles_claim:
            raise RuntimeError("AUTH_PROVIDER=local issues top-level plan / roles claims: no dotted JWT_*_CLAIM")
    store = settings.revocation_store.strip()
    if store not in ("", "memory", "memory://") and not store.startswith(("redis://", "rediss://")):
        raise RuntimeError(f"REVOCATION_STORE must be 'memory' or redis://..., got {settings.revocation_store!r}")
    from .entitlements import validate_entitlements

    try:
        validate_entitlements(settings)
    except (ValueError, OSError) as exc:
        raise RuntimeError(f"PLANS_FILE / plans are invalid: {exc}") from exc
    if settings.user_auth_required and cfg is None:
        raise RuntimeError("USER_AUTH_REQUIRED=true needs JWT_SECRET / JWT_PUBLIC_KEY to verify user tokens")


def _bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    return token.strip() if scheme.lower() == "bearer" else None


def _verify_jwt(token: str, settings: Settings, cfg: JwtConfig) -> Principal:
    if len(token) > MAX_TOKEN_CHARS:
        raise ApiError(401, "invalid_token", "Invalid token", headers=_challenge("invalid_token"))
    try:
        claims = jwt.decode(
            token,
            cfg.key,
            algorithms=cfg.algorithms,
            audience=settings.jwt_audience or None,
            issuer=settings.jwt_issuer or None,
            leeway=settings.jwt_leeway_s,
            options={"require": ["exp", "sub"], "verify_aud": bool(settings.jwt_audience),
                     "verify_iss": bool(settings.jwt_issuer)},
        )
    except jwt.ExpiredSignatureError:
        raise ApiError(401, "token_expired", "Token expired", headers=_challenge("invalid_token")) from None
    except jwt.PyJWTError:
        raise ApiError(401, "invalid_token", "Invalid token", headers=_challenge("invalid_token")) from None
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub or len(sub) > 128:
        raise ApiError(401, "invalid_token", "Invalid token", headers=_challenge("invalid_token"))
    jti, iat, exp = claims.get("jti"), claims.get("iat"), claims.get("exp")
    jti = jti if isinstance(jti, str) and 0 < len(jti) <= 128 else None
    iat = int(iat) if isinstance(iat, (int, float)) and not isinstance(iat, bool) else None
    exp = int(exp) if isinstance(exp, (int, float)) and not isinstance(exp, bool) else None
    _check_not_revoked(sub, jti, iat, settings)
    return Principal("user", sub, plan=_plan_claim(claims, settings), roles=_roles_claim(claims, settings),
                     jti=jti, iat=iat, exp=exp)


def _claim(claims: dict, path: str):
    value: object = claims
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _plan_claim(claims: dict, settings: Settings) -> str | None:
    value = _claim(claims, settings.jwt_plan_claim)
    return value.strip()[:64] if isinstance(value, str) and value.strip() else None


def _roles_claim(claims: dict, settings: Settings) -> tuple[str, ...]:
    value = _claim(claims, settings.jwt_roles_claim)
    items = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    return tuple(dict.fromkeys(r.strip().lower()[:32] for r in items[:10] if isinstance(r, str) and r.strip()))


def _check_not_revoked(sub: str, jti: str | None, iat: int | None, settings: Settings) -> None:
    try:
        revoked = get_revocation_store(settings.revocation_store).is_revoked(sub, jti, iat)
    except Exception as exc:  # noqa: BLE001 - store down: refuse, never "allow because we could not check"
        log_event("revocation_store_failed", logging.ERROR, error=type(exc).__name__)
        raise ApiError(503, "auth_unavailable", "Cannot verify the session right now; retry shortly",
                       headers={"Retry-After": "5"}) from None
    if revoked:
        raise ApiError(401, "token_revoked", "Session ended", headers=_challenge("invalid_token"))


def _challenge(error: str | None = None) -> dict[str, str]:
    return {"WWW-Authenticate": "Bearer" + (f' error="{error}"' if error else "")}


def _key_principal(candidate: str, keys: set[str]) -> Principal | None:
    # constant-time against EVERY key (no early exit on the first match's position)
    matched = False
    for k in keys:
        matched |= hmac.compare_digest(candidate.encode(), k.encode())
    return Principal("api_key", hashlib.sha256(candidate.encode()).hexdigest()[:12]) if matched else None


def _authenticate(request: Request, x_api_key: str | None, authorization: str | None, settings: Settings) -> Principal:
    keys, cfg = settings.api_key_set, jwt_config(settings)
    if not keys and cfg is None:
        return Principal("anonymous", client_ip(request, settings))
    bearer = _bearer(authorization)
    if bearer is not None and cfg is not None:
        return _verify_jwt(bearer, settings, cfg)
    if x_api_key is not None and keys:
        principal = _key_principal(x_api_key, keys)
        if principal is None:
            raise ApiError(401, "invalid_api_key", "Invalid or missing API key", headers=_challenge())
        return principal
    if cfg is not None:
        raise ApiError(401, "unauthorized", "Authentication required", headers=_challenge())
    raise ApiError(401, "invalid_api_key", "Invalid or missing API key", headers=_challenge())


def _gate(request: Request, x_api_key: str | None, authorization: str | None, settings: Settings,
          *, need_user: bool, public_without_credentials: bool) -> Principal:
    try:
        if public_without_credentials and authorization is None and x_api_key is None:
            principal = Principal("anonymous", client_ip(request, settings))
        else:
            principal = _authenticate(request, x_api_key, authorization, settings)
            if need_user and principal.kind != "user":
                raise ApiError(401, "unauthorized", "Sign-in required", headers=_challenge())
    except ApiError as exc:
        request.state.auth_error = exc.code
        if exc.status_code == 401 and not auth_failure_allowed(client_ip(request, settings), settings.auth_fail_limit):
            raise ApiError(429, "rate_limited", "Too many failed authentication attempts",
                           headers={"Retry-After": "60"}) from None
        raise
    request.state.principal = principal
    return principal


def require_auth(
    request: Request,
    x_api_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> Principal:
    """Router-level dependency of every SERVICE route (BOM, nesting, joints, hardware plan, assembly). Stores the
    principal on the request (limits + logs read it). With USER_AUTH_REQUIRED the caller must be a signed-in USER."""
    done = getattr(request.state, "principal", None)
    if done is not None and getattr(request.state, "preflight", False):
        return done  # app/preflight.py authenticated this request before reading its body
    return _gate(request, x_api_key, authorization, settings, need_user=settings.user_auth_required,
                 public_without_credentials=False)


def require_gate(
    request: Request,
    x_api_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> Principal:
    """Dependency of the PUBLIC data (material catalog): the modeller is free to use. With USER_AUTH_REQUIRED and no
    beta API-key gate it needs no credential at all (still rate limited per IP); a PRESENTED credential must be
    valid."""
    public = settings.user_auth_required and not settings.api_key_set
    return _gate(request, x_api_key, authorization, settings, need_user=False, public_without_credentials=public)
