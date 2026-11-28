"""REVOKING SESSIONS. A signed token is valid until `exp` on its own; this is what lets the server say "not any more":
sign-out (POST /v1/auth/logout), an administrator removing a user (POST /v1/admin/users/{sub}/revoke), a plan change
that must apply now, a stolen token.

Two kinds of entry, both checked on every authenticated request (app/auth.py):
  - one TOKEN id (`jti`)                 until that token would have expired anyway
  - one USER, "everything issued up to now" (`revoked_before`)   for REVOCATION_TTL_S (longer than any token lives)

Stores: `memory` (default: one process, lost on restart: local use) and `redis://...` (shared and restart-proof:
needed with more than one instance, same as the rate limits). If the store cannot be reached the request is REFUSED
(503 auth_unavailable): a revocation list that silently stops working would turn "revoked" into "allowed".
"""
from __future__ import annotations

import threading
import time
from functools import lru_cache
from typing import Protocol

REVOCATION_TTL_S = 7 * 24 * 3600


class RevocationStore(Protocol):
    def revoke_token(self, jti: str, exp: int) -> None: ...
    def revoke_user(self, sub: str, at: int) -> None: ...
    def is_revoked(self, sub: str, jti: str | None, iat: int | None) -> bool: ...


def _user_revoked(revoked_before: int | None, iat: int | None) -> bool:
    if revoked_before is None:
        return False
    return iat is None or iat <= revoked_before  # a token without `iat` cannot prove it is newer: treat as revoked


class MemoryRevocationStore:
    def __init__(self) -> None:
        self._tokens: dict[str, int] = {}
        self._users: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    def _purge(self, now: float) -> None:
        self._tokens = {j: e for j, e in self._tokens.items() if e > now}
        self._users = {s: v for s, v in self._users.items() if v[1] > now}

    def revoke_token(self, jti: str, exp: int) -> None:
        with self._lock:
            self._purge(time.time())
            self._tokens[jti] = exp

    def revoke_user(self, sub: str, at: int) -> None:
        with self._lock:
            self._purge(time.time())
            self._users[sub] = (at, time.time() + REVOCATION_TTL_S)

    def is_revoked(self, sub: str, jti: str | None, iat: int | None) -> bool:
        with self._lock:
            if jti is not None and self._tokens.get(jti, 0) > time.time():
                return True
            entry = self._users.get(sub)
            return _user_revoked(entry[0] if entry and entry[1] > time.time() else None, iat)


class RedisRevocationStore:
    def __init__(self, url: str) -> None:
        import redis  # optional dependency: pip install ".[redis]"

        self._r = redis.Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1, decode_responses=True)

    def revoke_token(self, jti: str, exp: int) -> None:
        self._r.set(f"rev:jti:{jti}", "1", ex=max(1, exp - int(time.time())))

    def revoke_user(self, sub: str, at: int) -> None:
        self._r.set(f"rev:user:{sub}", str(at), ex=REVOCATION_TTL_S)

    def is_revoked(self, sub: str, jti: str | None, iat: int | None) -> bool:
        pipe = self._r.pipeline()
        pipe.exists(f"rev:jti:{jti}") if jti else pipe.echo("0")
        pipe.get(f"rev:user:{sub}")
        token_hit, user_at = pipe.execute()
        if jti and token_hit:
            return True
        return _user_revoked(int(user_at) if user_at is not None else None, iat)


@lru_cache(maxsize=4)
def get_revocation_store(uri: str) -> RevocationStore:
    if uri.startswith(("redis://", "rediss://")):
        return RedisRevocationStore(uri)
    if uri in ("", "memory", "memory://"):
        return MemoryRevocationStore()
    raise ValueError(f"REVOCATION_STORE must be 'memory' or redis://..., got {uri!r}")
