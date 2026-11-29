from functools import lru_cache
from typing import Annotated

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # env_ignore_empty: "DOCS_ENABLED=" (a blank line in .env, as in .env.example) means "not set", not "an empty bool"
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)

    env: str = "development"
    cors_origins: str = "http://localhost:5173,http://localhost:4321"
    api_keys: str = ""  # beta gate: comma-separated keys accepted in X-API-Key (empty = no key gate)

    # Per-user auth (JWT, e.g. Supabase / Auth0 / self-issued). Empty = no JWT accepted.
    jwt_secret: str = ""  # HS* algorithms: shared secret (>= 32 chars)
    jwt_public_key: str = ""  # RS* / ES* / PS* / EdDSA: PEM public key of the issuer
    jwt_algorithms: str = "HS256"  # allow-list; one FAMILY only (symmetric or asymmetric), never "none"
    jwt_audience: str = ""  # required `aud` when set
    jwt_issuer: str = ""  # required `iss` when set
    jwt_leeway_s: int = 10  # clock skew tolerated on exp / nbf / iat

    # USER SIGN-IN. The API only ever VERIFIES bearer tokens (JWT_* above); who ISSUES them is pluggable:
    #   AUTH_PROVIDER=none   tokens come from an external identity service (Supabase / Auth0 / ...), no login here
    #   AUTH_PROVIDER=local  development only: POST /v1/auth/login checks LOCAL_USERS and signs an HS256 token with
    #                        JWT_SECRET (refused when ENV=production)
    # USER_AUTH_REQUIRED=true: every service endpoint (BOM, nesting, joints, hardware plan, assembly) needs a USER
    # token; an API key alone is not enough. The material catalog stays public, so the modeller itself is free to use.
    auth_provider: str = "none"
    local_users: str = ""  # "alberto:pw1,demo:pw2" (local provider only, plaintext is fine for local tests)
    token_ttl_s: int = 3600  # lifetime of a token issued by the local provider
    user_auth_required: bool = False

    # Proxies in front of the app that we trust to append to X-Forwarded-For (see app/clientip.py).
    # 0 = no proxy: the socket peer is the caller (header ignored). 1 = Cloud Run / Render / Fly / Railway.
    # NEVER a guess:
    # too high lets a client choose its own IP, too low makes every caller look like the proxy.
    trusted_proxy_hops: Annotated[int, Field(ge=0, le=5)] = 0

    # AUTHORIZATION (app/entitlements.py, app/revocation.py). Off by default.
    entitlements_enabled: bool = False  # plans / quotas on the service endpoints
    default_plan: str = "free"  # plan of a user whose token carries no (or an unknown) plan
    # JSON {"plan": {"features": [...], "quotas": {"nesting": "5/day"}}}; empty = built-in free / pro
    plans_file: str = ""
    jwt_plan_claim: str = "plan"  # where the plan lives in the token (dotted path ok: app_metadata.plan)
    jwt_roles_claim: str = "roles"  # list of role names, or one string
    revocation_store: str = "memory"  # "memory" (one process) | "redis://..." (shared, restart-proof)

    # DENIAL OF SERVICE (app/preflight.py, app/concurrency.py FairAdmission, app/resultcache.py)
    # a design body must arrive within this (408 request_timeout): no trickling clients
    body_read_timeout_s: float = 15.0
    nesting_per_user: int = 1  # simultaneous nestings one user may have running (0 = no cap)
    nesting_per_ip: int = 3  # ... and one client IP (0 = no cap): many accounts from one place
    nesting_queue_wait_s: float = 1.0  # wait this long for a free slot before 503 busy (absorbs short bursts)
    nesting_cache_entries: int = 64  # identical nesting requests are answered from memory (0 = off)
    nesting_cache_ttl_s: float = 600.0

    # Rate limits (slowapi / limits syntax: "60/minute", "5/second"). Keyed by user, API key or IP.
    rate_limit: str = "60/minute"  # all /v1 calls of one caller together
    rate_limit_heavy: str = "10/minute"  # /v1/nesting on top of the above
    rate_limit_storage: str = "memory://"  # "redis://..." once there is more than one instance
    auth_fail_limit: str = "20/minute"  # failed authentications per client IP, then 429

    docs_enabled: bool | None = None  # /docs, /redoc, /openapi.json; default: on except in production
    max_body_bytes: int = 2_000_000  # request body cap (413 above)
    nesting_timeout_s: float = 10.0  # CPU budget of one /v1/nesting call (503 nesting_timeout above)
    max_concurrent_nestings: int = 4  # simultaneous /v1/nesting calls (503 busy above) = worker processes
    nesting_executor: str = "process"  # "process": worker processes (web process stays responsive) | "thread"
    nesting_worker_nice: int = 10  # CPU priority of the workers (Unix): the web process wins

    @property
    def cors_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def is_production(self) -> bool:
        return self.env.strip().lower() == "production"

    @property
    def docs_on(self) -> bool:
        return self.docs_enabled if self.docs_enabled is not None else not self.is_production

    @property
    def jwt_algorithm_list(self) -> list[str]:
        return [a.strip() for a in self.jwt_algorithms.split(",") if a.strip()]

    @property
    def local_user_profiles(self) -> dict[str, tuple[str | None, tuple[str, ...]]]:
        """LOCAL_USERS "name:password[:plan[:role+role]]" -> {name: (plan, roles)}."""
        out: dict[str, tuple[str | None, tuple[str, ...]]] = {}
        for item in self.local_users.split(","):
            parts = item.strip().split(":")
            if len(parts) >= 2 and parts[0].strip() and parts[1]:
                plan = parts[2].strip() if len(parts) > 2 and parts[2].strip() else None
                roles = tuple(r.strip() for r in parts[3].split("+") if r.strip()) if len(parts) > 3 else ()
                out[parts[0].strip()] = (plan, roles)
        return out

    @property
    def local_user_map(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for item in self.local_users.split(","):
            parts = item.strip().split(":")
            if len(parts) >= 2 and parts[0].strip() and parts[1]:
                out[parts[0].strip()] = parts[1]
        return out

    @property
    def api_key_set(self) -> set[str]:
        return {k.strip() for k in self.api_keys.split(",") if k.strip()}


@lru_cache
def get_settings() -> Settings:
    return Settings()
