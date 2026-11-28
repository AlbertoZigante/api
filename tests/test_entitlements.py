"""R5 (entitlements) and R6 (authorization model + revocation): plans, quotas, roles, sign-out, admin revoke."""
import json
import os
import time

import jwt
import pytest

from app.auth import validate_settings
from app.config import Settings, get_settings
from app.main import app
from app.ratelimit import reset_limits
from app.revocation import MemoryRevocationStore, RedisRevocationStore, get_revocation_store

SECRET = "s" * 40
USERS = "alberto:pw-a:pro:admin,demo:pw-d:free,basic:pw-b:basic"
BASE = dict(auth_provider="local", local_users=USERS, jwt_secret=SECRET, user_auth_required=True,
            entitlements_enabled=True, rate_limit="100000/minute", rate_limit_heavy="100000/minute",
            auth_fail_limit="100000/minute")
BODY = {"panels": []}


@pytest.fixture()
def plans_file(tmp_path):
    path = tmp_path / "plans.json"
    path.write_text(json.dumps({
        "free": {"features": ["bom", "joints", "hardware_plan", "assembly", "nesting"], "quotas": {"nesting": "2/day"}},
        "basic": {"features": ["bom", "joints"], "quotas": {}},
        "pro": {"features": ["bom", "joints", "hardware_plan", "assembly", "nesting"], "quotas": {}},
    }))
    return str(path)


@pytest.fixture()
def configure(plans_file):
    reset_limits()
    get_revocation_store.cache_clear()

    def _apply(**kw):
        app.dependency_overrides[get_settings] = lambda: Settings(**{**BASE, "plans_file": plans_file, **kw})
        get_settings.cache_clear()

    _apply()
    yield _apply
    app.dependency_overrides.pop(get_settings, None)
    get_settings.cache_clear()
    get_revocation_store.cache_clear()


def login(client, user, pwd):
    r = client.post("/v1/auth/login", json={"username": user, "password": pwd})
    assert r.status_code == 200, r.text
    return r.json()["accessToken"]


def h(token):
    return {"Authorization": f"Bearer {token}"}


def forge(**claims):
    base = {"sub": "ext|1", "iat": int(time.time()), "exp": int(time.time()) + 600}
    return jwt.encode({**base, **claims}, SECRET, algorithm="HS256")


# ------------------------------------------------------------------ R5: plans and quotas
def test_token_carries_plan_roles_and_an_id(client, configure):
    c = jwt.decode(login(client, "alberto", "pw-a"), SECRET, algorithms=["HS256"])
    assert c["plan"] == "pro" and c["roles"] == ["admin"] and len(c["jti"]) == 32


def test_a_plan_without_the_feature_is_403_plan_required(client, configure):
    t = login(client, "basic", "pw-b")
    assert client.post("/v1/bom", json=BODY, headers=h(t)).status_code == 200
    for path in ("/v1/nesting", "/v1/assembly", "/v1/hardware-plan"):
        r = client.post(path, json=BODY, headers=h(t))
        assert r.status_code == 403 and r.json()["code"] == "plan_required", path


def test_daily_quota_is_per_user_and_per_feature(client, configure):
    demo, pro = login(client, "demo", "pw-d"), login(client, "alberto", "pw-a")
    assert [client.post("/v1/nesting", json=BODY, headers=h(demo)).status_code for _ in range(2)] == [200, 200]
    r = client.post("/v1/nesting", json=BODY, headers=h(demo))
    assert r.status_code == 429 and r.json()["code"] == "quota_exceeded" and int(r.headers["Retry-After"]) > 0
    assert client.post("/v1/bom", json=BODY, headers=h(demo)).status_code == 200  # another feature: no quota
    assert client.post("/v1/nesting", json=BODY, headers=h(pro)).status_code == 200  # another user: own budget


def test_me_shows_plan_features_and_what_is_left(client, configure):
    t = login(client, "demo", "pw-d")
    client.post("/v1/nesting", json=BODY, headers=h(t))
    me = client.get("/v1/auth/me", headers=h(t)).json()
    assert me["plan"] == "free" and me["roles"] == [] and "nesting" in me["features"]
    assert me["quotas"] == [{"feature": "nesting", "limit": 2, "remaining": 1, "resetsInS": me["quotas"][0]["resetsInS"]}]
    assert 0 < me["quotas"][0]["resetsInS"] <= 86400


def test_a_forged_plan_claim_is_worthless(client, configure):
    fake = jwt.encode({"sub": "x", "plan": "pro", "exp": int(time.time()) + 600}, "o" * 40, algorithm="HS256")
    assert client.post("/v1/nesting", json=BODY, headers=h(fake)).json()["code"] == "invalid_token"


def test_unknown_or_malformed_plan_gets_the_default_plan_never_more(client, configure):
    for claims in ({"plan": "platinum"}, {"plan": 7}, {"plan": ["pro"]}, {}):
        r = client.post("/v1/assembly", json=BODY, headers=h(forge(**claims)))  # default plan 'free' includes assembly
        assert r.status_code == 200, claims
    configure(default_plan="basic")
    assert client.post("/v1/assembly", json=BODY, headers=h(forge(plan="platinum"))).status_code == 403


def test_plan_claim_can_live_in_a_nested_claim_of_an_external_service(client, configure):
    configure(jwt_plan_claim="app_metadata.plan", jwt_roles_claim="app_metadata.roles")
    t = forge(app_metadata={"plan": "basic", "roles": ["Admin"]})
    assert client.post("/v1/nesting", json=BODY, headers=h(t)).json()["code"] == "plan_required"
    assert client.get("/v1/auth/me", headers=h(t)).json()["roles"] == ["admin"]  # roles are normalised


def test_entitlements_off_changes_nothing(client, configure):
    configure(entitlements_enabled=False)
    t = login(client, "basic", "pw-b")
    assert client.post("/v1/nesting", json=BODY, headers=h(t)).status_code == 200
    assert client.get("/v1/auth/me", headers=h(t)).json()["plan"] is None


# ------------------------------------------------------------------ R6: roles
def test_admin_endpoint_needs_the_admin_role(client, configure):
    demo, admin = login(client, "demo", "pw-d"), login(client, "alberto", "pw-a")
    assert client.post("/v1/admin/users/local:demo/revoke").status_code == 401  # no token
    r = client.post("/v1/admin/users/local:demo/revoke", headers=h(demo))
    assert r.status_code == 403 and r.json()["code"] == "forbidden"
    assert client.post("/v1/admin/users/local:demo/revoke", headers=h(admin)).status_code == 204


def test_a_role_claim_signed_by_someone_else_gives_no_admin(client, configure):
    fake = jwt.encode({"sub": "x", "roles": ["admin"], "exp": int(time.time()) + 600}, "o" * 40, algorithm="HS256")
    assert client.post("/v1/admin/users/local:demo/revoke", headers=h(fake)).status_code == 401


# ------------------------------------------------------------------ R6: revocation
def test_logout_ends_that_session_only(client, configure):
    first, second = login(client, "demo", "pw-d"), login(client, "demo", "pw-d")
    assert client.post("/v1/auth/logout", headers=h(first)).status_code == 204
    r = client.post("/v1/bom", json=BODY, headers=h(first))
    assert r.status_code == 401 and r.json()["code"] == "token_revoked"
    assert client.post("/v1/bom", json=BODY, headers=h(second)).status_code == 200  # the other device stays signed in


def test_admin_revoke_ends_every_session_of_the_user_but_not_the_next_login(client, configure, monkeypatch):
    demo, admin = login(client, "demo", "pw-d"), login(client, "alberto", "pw-a")
    assert client.post("/v1/bom", json=BODY, headers=h(demo)).status_code == 200
    assert client.post("/v1/admin/users/local:demo/revoke", headers=h(admin)).status_code == 204
    assert client.post("/v1/bom", json=BODY, headers=h(demo)).json()["code"] == "token_revoked"
    assert client.post("/v1/bom", json=BODY, headers=h(admin)).status_code == 200  # someone else: untouched
    time.sleep(1.1)  # iat has 1 s resolution: a token issued after the revocation second is a new session
    assert client.post("/v1/bom", json=BODY, headers=h(login(client, "demo", "pw-d"))).status_code == 200


def test_revocation_store_down_refuses_instead_of_allowing(client, configure, monkeypatch):
    store = get_revocation_store("memory")

    def boom(*a, **k):
        raise ConnectionError("redis down")

    monkeypatch.setattr(store, "is_revoked", boom)
    t = login(client, "demo", "pw-d")
    r = client.post("/v1/bom", json=BODY, headers=h(t))
    assert r.status_code == 503 and r.json()["code"] == "auth_unavailable" and r.headers["Retry-After"] == "5"


def test_memory_store_semantics():
    s = MemoryRevocationStore()
    now = int(time.time())
    s.revoke_token("j1", now + 60)
    assert s.is_revoked("u", "j1", now) and not s.is_revoked("u", "j2", now)
    s.revoke_user("u", now)
    assert s.is_revoked("u", None, now - 5) and s.is_revoked("u", "x", now)  # issued up to the revocation: gone
    assert not s.is_revoked("u", "x", now + 1)  # issued after: a new session
    assert s.is_revoked("u", None, None)  # no iat: cannot prove it is newer
    assert not s.is_revoked("someone-else", None, now - 5)
    s.revoke_token("old", now - 1)
    assert not s.is_revoked("z", "old", now)  # an expired entry is forgotten


@pytest.mark.skipif(not os.environ.get("TEST_REDIS_URL"), reason="set TEST_REDIS_URL=redis://localhost:6379/15")
def test_redis_store_is_shared_between_instances():
    url = os.environ["TEST_REDIS_URL"]
    a, b = RedisRevocationStore(url), RedisRevocationStore(url)
    a._r.flushdb()
    now = int(time.time())
    a.revoke_token("jx", now + 60)
    a.revoke_user("u1", now)
    assert b.is_revoked("u1", "jx", now + 5) and b.is_revoked("u1", None, now) and not b.is_revoked("u2", "jy", now)
    a._r.flushdb()


# ------------------------------------------------------------------ startup validation
@pytest.mark.parametrize("kw,msg", [
    (dict(local_users="a:b:nope"), "unknown plan"),
    (dict(default_plan="ghost"), "DEFAULT_PLAN"),
    (dict(revocation_store="mysql://x"), "REVOCATION_STORE"),
    (dict(jwt_plan_claim="app.plan"), "dotted"),
])
def test_bad_authorization_config_stops_the_process(plans_file, kw, msg):
    base = {**BASE, "plans_file": plans_file}
    with pytest.raises(RuntimeError, match=msg):
        validate_settings(Settings(**{**base, **kw}))


def test_malformed_plans_file_stops_the_process(tmp_path):
    for body, msg in (({"x": {"features": ["teleport"]}}, "unknown feature"),
                      ({"x": {"features": ["bom"], "quotas": {"nesting": "1/day"}}}, "does not include"),
                      ({"x": {"features": ["bom"], "quotas": {"bom": "banana"}}}, "")):
        f = tmp_path / "p.json"
        f.write_text(json.dumps(body))
        with pytest.raises(RuntimeError, match=msg or "."):
            validate_settings(Settings(**{**BASE, "plans_file": str(f), "default_plan": "x", "local_users": "a:b:x"}))
