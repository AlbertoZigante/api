"""User sign-in: pluggable token issuer (local development provider), service endpoints gated by a USER token,
public catalog (the modeller stays free to use)."""
import time

import jwt
import pytest

from app.auth import validate_settings
from app.config import Settings, get_settings
from app.main import app
from app.ratelimit import reset_limits

SECRET = "s" * 40
USERS = "alberto:pw-alberto,demo:pw-demo"
LOCAL = dict(auth_provider="local", local_users=USERS, jwt_secret=SECRET, user_auth_required=True)
BODY = {"panels": []}


@pytest.fixture()
def configure():
    reset_limits()

    def _apply(**kw):
        defaults = {"rate_limit": "100000/minute", "rate_limit_heavy": "100000/minute", "auth_fail_limit": "100000/minute"}
        app.dependency_overrides[get_settings] = lambda: Settings(**{**defaults, **kw})

    yield _apply
    app.dependency_overrides.pop(get_settings, None)


def login(client, user="alberto", pwd="pw-alberto"):
    return client.post("/v1/auth/login", json={"username": user, "password": pwd})


def bearer(t):
    return {"Authorization": f"Bearer {t}"}


SERVICES = [("/v1/bom", BODY), ("/v1/nesting", BODY), ("/v1/joints", BODY), ("/v1/hardware-plan", BODY),
            ("/v1/assembly", BODY)]


def test_login_returns_a_verifiable_token(client, configure):
    configure(**LOCAL)
    r = login(client)
    assert r.status_code == 200
    body = r.json()
    assert body["tokenType"] == "Bearer" and body["expiresIn"] == 3600
    assert body["user"] == {"id": "local:alberto", "name": "alberto"}
    claims = jwt.decode(body["accessToken"], SECRET, algorithms=["HS256"])
    assert claims["sub"] == "local:alberto" and claims["exp"] - claims["iat"] == 3600 and "password" not in claims


def test_wrong_credentials_are_a_generic_401(client, configure):
    configure(**LOCAL)
    for user, pwd in (("alberto", "nope"), ("ghost", "pw-alberto"), ("ghost", "x")):
        r = login(client, user, pwd)
        assert r.status_code == 401 and r.json()["code"] == "invalid_credentials"
        assert "alberto" not in r.text and "ghost" not in r.text  # never says which half was wrong


def test_login_failures_are_throttled(client, configure):
    configure(**{**LOCAL, "auth_fail_limit": "3/minute"})
    codes = [login(client, "alberto", "bad").status_code for _ in range(5)]
    assert codes[:3] == [401, 401, 401] and codes[3:] == [429, 429]


@pytest.mark.parametrize("path,body", SERVICES)
def test_service_endpoints_need_a_user_token(client, configure, path, body):
    configure(**LOCAL)
    assert client.post(path, json=body).status_code == 401
    token = login(client).json()["accessToken"]
    assert client.post(path, json=body, headers=bearer(token)).status_code != 401


def test_api_key_alone_is_not_a_user(client, configure):
    configure(**LOCAL, api_keys="beta-key")
    r = client.post("/v1/bom", json=BODY, headers={"X-API-Key": "beta-key"})
    assert r.status_code == 401 and r.json()["code"] == "unauthorized"


def test_expired_and_forged_tokens_are_refused(client, configure):
    configure(**LOCAL)
    old = jwt.encode({"sub": "local:alberto", "exp": int(time.time()) - 600}, SECRET, algorithm="HS256")
    forged = jwt.encode({"sub": "local:alberto", "exp": int(time.time()) + 600}, "o" * 40, algorithm="HS256")
    assert client.post("/v1/bom", json=BODY, headers=bearer(old)).json()["code"] == "token_expired"
    assert client.post("/v1/bom", json=BODY, headers=bearer(forged)).json()["code"] == "invalid_token"


def test_catalog_and_config_stay_public(client, configure):
    configure(**LOCAL)
    assert client.get("/v1/catalog/materials").status_code == 200  # the modeller is free to use
    cfg = client.get("/v1/auth/config").json()
    assert cfg == {"provider": "local", "loginAvailable": True, "loginRequired": True}
    assert client.get("/v1/version").status_code == 200


def test_a_presented_bad_token_is_refused_even_on_the_public_catalog(client, configure):
    configure(**LOCAL)
    assert client.get("/v1/catalog/materials", headers=bearer("junk")).status_code == 401


def test_me_validates_the_session(client, configure):
    configure(**LOCAL)
    assert client.get("/v1/auth/me").status_code == 401
    token = login(client, "demo", "pw-demo").json()["accessToken"]
    me = client.get("/v1/auth/me", headers=bearer(token)).json()
    assert me["id"] == "local:demo" and me["kind"] == "user" and me["plan"] is None  # entitlements off here


def test_without_a_provider_there_is_no_login_and_nothing_changes(client, configure):
    configure()
    assert client.get("/v1/auth/config").json() == {"provider": "none", "loginAvailable": False, "loginRequired": False}
    assert login(client).status_code == 404
    assert client.post("/v1/bom", json=BODY).status_code == 200  # open dev mode as before


def test_external_identity_service_tokens_work_without_the_local_provider(client, configure):
    """AUTH_PROVIDER=none + USER_AUTH_REQUIRED: tokens from any issuer the JWT_* settings trust (Supabase, Auth0...)."""
    configure(user_auth_required=True, jwt_secret=SECRET)
    t = jwt.encode({"sub": "auth0|123", "exp": int(time.time()) + 600}, SECRET, algorithm="HS256")
    assert client.post("/v1/bom", json=BODY).status_code == 401
    assert client.post("/v1/bom", json=BODY, headers=bearer(t)).status_code == 200
    assert login(client).status_code == 404


@pytest.mark.parametrize("kw,msg", [
    (dict(auth_provider="local", local_users=USERS, jwt_secret=SECRET, env="production"), "development only"),
    (dict(auth_provider="local", jwt_secret=SECRET), "LOCAL_USERS"),
    (dict(auth_provider="local", local_users=USERS), "JWT_SECRET"),
    (dict(auth_provider="local", local_users=USERS, jwt_secret="short"), "JWT_SECRET"),
    (dict(auth_provider="ldap"), "AUTH_PROVIDER"),
    (dict(user_auth_required=True), "USER_AUTH_REQUIRED"),
])
def test_unsafe_configuration_stops_the_process(kw, msg):
    with pytest.raises((RuntimeError, ValueError), match=msg):
        validate_settings(Settings(**kw))


def test_passwords_never_reach_logs_or_responses(client, configure, caplog):
    configure(**LOCAL)
    with caplog.at_level("INFO"):
        login(client, "alberto", "pw-alberto")
        login(client, "alberto", "wrong-secret-xyz")
    assert "pw-alberto" not in caplog.text and "wrong-secret-xyz" not in caplog.text
