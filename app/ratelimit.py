"""RATE LIMITING on slowapi's Limiter (storage + moving-window strategy from `limits`), applied as FastAPI
dependencies AFTER authentication so the bucket is the caller's identity (user / API key), not just an IP.

- `rate_limit()`        every /v1 route: one shared bucket per caller (settings.rate_limit, default 60/minute)
- `rate_limit_heavy()`  /v1/nesting on top of it (settings.rate_limit_heavy, default 10/minute)
- `auth_failure_allowed` failed logins per client IP (settings.auth_fail_limit), so keys / tokens cannot be brute-forced
/health and /v1/version are never limited (platform probes).

STORAGE. `memory://` (default) counts per PROCESS: a restart forgets everything and N instances give N x the limit.
With several instances (or to survive restarts) set RATE_LIMIT_STORAGE=redis://host:6379/0
(needs `pip install ".[redis]"`).
If the shared storage fails at runtime the API does NOT go down and does NOT go open: it keeps limiting with a
per-process counter (the limit degrades to N x) and logs one warning per minute until the storage is back.
"""
from __future__ import annotations

import logging
import math
import time

from fastapi import Depends, Request
from limits import RateLimitItem, parse
from limits.storage import MemoryStorage
from limits.strategies import MovingWindowRateLimiter
from slowapi import Limiter

from .clientip import client_ip
from .config import Settings, get_settings
from .errors import ApiError
from .logs import log_event

limiter = Limiter(key_func=lambda request: "n/a", strategy="moving-window",
                  storage_uri=get_settings().rate_limit_storage)


_fallback = MovingWindowRateLimiter(MemoryStorage())  # per-process, used only while the shared storage is failing
_last_warning = float("-inf")  # time.monotonic() can be small on a freshly booted machine / container


def _item(spec: str) -> RateLimitItem:
    return parse(spec)


def _storage_failed(exc: Exception) -> None:
    global _last_warning
    now = time.monotonic()
    if now - _last_warning >= 60:
        _last_warning = now
        log_event("rate_limit_storage_failed", logging.WARNING, error=type(exc).__name__,
                  effect="counting per process until the storage is back")


def _count(item: RateLimitItem, *identifiers: str) -> bool:
    """One hit on the shared storage; on a storage error, one hit on the per-process fallback (never a 500)."""
    try:
        return bool(limiter.limiter.hit(item, *identifiers))
    except Exception as exc:  # noqa: BLE001 - redis errors, timeouts, DNS, anything the storage raises
        _storage_failed(exc)
        return bool(_fallback.hit(item, *identifiers))


def _retry_after(item: RateLimitItem, *identifiers: str) -> int:
    for engine in (limiter.limiter, _fallback):
        try:
            return max(1, math.ceil(engine.get_window_stats(item, *identifiers).reset_time - time.time()))
        except Exception:  # noqa: BLE001 - a storage hiccup must not turn a 429 into a 500
            continue
    return 1


def _hit(spec: str, scope: str, key: str, detail: str) -> None:
    item = _item(spec)
    if not _count(item, scope, key):
        raise ApiError(429, "rate_limited", detail, headers={"Retry-After": str(_retry_after(item, scope, key))})


def quota_hit(spec: str, feature: str, key: str) -> None:
    """One use of a plan quota ("N/day" per user and feature). Same storage and fallback rules as the rate limits."""
    item = _item(spec)
    if not _count(item, "quota", feature, key):
        raise ApiError(429, "quota_exceeded", f"Your plan's quota for {feature} is used up ({spec})",
                       headers={"Retry-After": str(_retry_after(item, "quota", feature, key))})


def quota_status(spec: str, feature: str, key: str) -> tuple[int, int, int]:
    """(limit, remaining, resets in seconds) without consuming anything."""
    item = _item(spec)
    for engine in (limiter.limiter, _fallback):
        try:
            stats = engine.get_window_stats(item, "quota", feature, key)
            return item.amount, max(0, stats.remaining), max(0, math.ceil(stats.reset_time - time.time()))
        except Exception:  # noqa: BLE001
            continue
    return item.amount, item.amount, 0


def auth_failure_allowed(ip: str, spec: str) -> bool:
    """Records one failed authentication of `ip`; False once the budget is spent."""
    return _count(_item(spec), "authfail", ip)


def _caller(request: Request, settings: Settings) -> str:
    p = getattr(request.state, "principal", None)
    return p.label if p else f"ip:{client_ip(request, settings)}"


def rate_limit(request: Request, settings: Settings = Depends(get_settings)) -> None:
    if getattr(request.state, "preflight", False):
        return  # already counted by app/preflight.py
    _hit(settings.rate_limit, "api", _caller(request, settings), "Too many requests; slow down")


def rate_limit_heavy(request: Request, settings: Settings = Depends(get_settings)) -> None:
    if getattr(request.state, "preflight", False):
        return
    _hit(settings.rate_limit_heavy, "heavy", _caller(request, settings), "Too many nesting requests; slow down")


def reset_limits() -> None:
    """Test helper: forget every counter."""
    limiter.reset()
    _fallback.storage.reset()
