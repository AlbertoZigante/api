"""WHAT A SIGNED-IN USER MAY DO (authorization), as opposed to WHO THEY ARE (authentication, app/auth.py).

Three separate questions, three mechanisms:
  1. PLAN      -> which features (endpoints) the user's plan includes            (403 plan_required)
  2. QUOTA     -> how many times per day the plan lets them use a feature        (429 quota_exceeded)
  3. ROLE      -> who may use administrative endpoints (revoke a user, ...)      (403 forbidden)

Where the facts come from: the plan and the roles are CLAIMS of the signed token (JWT_PLAN_CLAIM / JWT_ROLES_CLAIM,
dotted paths allowed: `app_metadata.plan`), so any identity service can provide them. What each plan INCLUDES is
defined here (or in a JSON file, PLANS_FILE) because that is a product decision, not an identity one. A plan change
reaches the user with their next token; to force it sooner, revoke the user (app/revocation.py).

Everything is off unless ENTITLEMENTS_ENABLED=true, so existing deployments keep working.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from fastapi import Depends, Request
from limits import parse

from .auth import Principal
from .config import Settings, get_settings
from .errors import ApiError
from .ratelimit import quota_hit

FEATURES = ("bom", "joints", "hardware_plan", "assembly", "nesting")  # one per service endpoint family


@dataclass(frozen=True)
class Plan:
    name: str
    features: frozenset[str]
    quotas: dict[str, str]  # feature -> "N/day" (absent = unlimited, still subject to the rate limit)
    # max nestings the users of this plan may run AT THE SAME TIME on one instance, all together
    nesting_slots: int | None = None


# Placeholders for local testing: the real numbers are a business decision (edit here or set PLANS_FILE).
DEFAULT_PLANS: dict[str, Plan] = {
    "free": Plan("free", frozenset(FEATURES), {"nesting": "5/day", "assembly": "10/day", "hardware_plan": "20/day"}, 2),
    "pro": Plan("pro", frozenset(FEATURES), {}),
}


def _parse_plans(raw: dict) -> dict[str, Plan]:
    plans: dict[str, Plan] = {}
    for name, body in raw.items():
        features = set(body.get("features", []))
        unknown = features - set(FEATURES)
        if unknown:
            raise ValueError(f"plan {name!r}: unknown feature(s) {sorted(unknown)} (known: {list(FEATURES)})")
        quotas = dict(body.get("quotas", {}))
        for feature, spec in quotas.items():
            if feature not in features:
                raise ValueError(f"plan {name!r}: quota for {feature!r}, which the plan does not include")
            parse(spec)  # raises on a bad "N/day" string
        slots = body.get("nesting_slots")
        if slots is not None and (not isinstance(slots, int) or isinstance(slots, bool) or slots < 1):
            raise ValueError(f"plan {name!r}: nesting_slots must be a positive integer")
        plans[name] = Plan(name, frozenset(features), quotas, slots)
    return plans


@lru_cache(maxsize=8)
def _load_file(path: str, mtime: float) -> dict[str, Plan]:  # mtime in the key: editing the file takes effect
    return _parse_plans(json.loads(Path(path).read_text(encoding="utf-8")))


def load_plans(settings: Settings) -> dict[str, Plan]:
    if not settings.plans_file:
        return DEFAULT_PLANS
    path = Path(settings.plans_file)
    return _load_file(str(path), path.stat().st_mtime)


def validate_entitlements(settings: Settings) -> None:
    """Startup check: a typo in the plans must stop the process, not silently grant or deny features."""
    plans = load_plans(settings)  # raises on a malformed file
    if settings.entitlements_enabled:
        if settings.default_plan not in plans:
            raise RuntimeError(f"DEFAULT_PLAN {settings.default_plan!r} is not a defined plan ({sorted(plans)})")
        for user, (plan, _roles) in settings.local_user_profiles.items():
            if plan and plan not in plans:
                raise RuntimeError(f"LOCAL_USERS: {user!r} has unknown plan {plan!r} ({sorted(plans)})")


@dataclass(frozen=True)
class Entitlement:
    plan: Plan
    roles: frozenset[str]


def entitlement_for(principal: Principal, settings: Settings) -> Entitlement:
    plans = load_plans(settings)
    # An unknown plan name (a claim the plans do not define) gets the DEFAULT plan, never an implicit "everything".
    plan = plans.get(principal.plan or "", plans[settings.default_plan])
    return Entitlement(plan, frozenset(principal.roles))


def _principal(request: Request) -> Principal:
    principal = getattr(request.state, "principal", None)
    if principal is None:  # a route forgot require_auth: refuse rather than guess
        raise ApiError(401, "unauthorized", "Authentication required")
    return principal


PATH_FEATURE = {"/v1/bom": "bom", "/v1/joints": "joints", "/v1/hardware-plan": "hardware_plan",
                "/v1/assembly": "assembly", "/v1/nesting": "nesting"}


def check_feature(request: Request, settings: Settings, feature: str) -> None:
    """The plan must include `feature` and its daily quota must have room (a no-op while entitlements are off)."""
    if not settings.entitlements_enabled:
        return
    principal = _principal(request)
    ent = entitlement_for(principal, settings)
    if feature not in ent.plan.features:
        raise ApiError(403, "plan_required", f"Your plan ({ent.plan.name}) does not include {feature}")
    spec = ent.plan.quotas.get(feature)
    if spec:
        quota_hit(spec, feature, principal.label)


def require_feature(feature: str):
    """Route dependency (after require_auth + rate_limit): the plan must include `feature`, and the daily quota must
    have room. A request counts against the quota when it is accepted for processing (also if it then fails
    validation): the quota guards the capacity, not the successes."""
    assert feature in FEATURES, feature

    def dependency(request: Request, settings: Settings = Depends(get_settings)) -> None:
        if getattr(request.state, "preflight", False):
            return  # app/preflight.py already did this, from the headers, before the body was read
        check_feature(request, settings, feature)

    return dependency


def require_role(role: str):
    """Route dependency: the signed token must carry `role`. Independent of ENTITLEMENTS_ENABLED (administration is
    never open by default: with no token there is no role)."""

    def dependency(request: Request) -> Principal:
        principal = _principal(request)
        if role not in principal.roles:
            raise ApiError(403, "forbidden", "This action needs a role you do not have")
        return principal

    return dependency
