"""R8: the caller's IP. A client must not be able to choose it (X-Forwarded-For is client-writable)."""
import pytest

from app.clientip import resolve_client_ip
from app.config import Settings, get_settings
from app.main import app
from app.ratelimit import reset_limits

P = "10.0.0.7"  # the socket peer: the platform proxy


@pytest.mark.parametrize("peer,xff,hops,expected", [
    (P, None, 0, "10.0.0.7"),                                  # no proxy configured: header ignored
    (P, "1.2.3.4", 0, "10.0.0.7"),                             # ... even if present (it is a lie)
    (P, "203.0.113.9", 1, "203.0.113.9"),                      # one trusted proxy appended the real client
    (P, "6.6.6.6, 203.0.113.9", 1, "203.0.113.9"),             # spoofed left entry is ignored
    (P, "6.6.6.6, 203.0.113.9, 198.51.100.2", 2, "203.0.113.9"),  # two trusted hops (CDN + platform)
    (P, "6.6.6.6", 2, "10.0.0.7"),                             # fewer entries than trusted hops: not from our proxies
    (P, None, 1, "10.0.0.7"),                                  # trusted hop configured but no header: the peer
    (P, "not-an-ip", 1, "10.0.0.7"),                           # junk never becomes a bucket key or a log value
    (P, "  ,  ", 1, "10.0.0.7"),
    (P, "2001:db8:1:2:aaaa:bbbb:cccc:dddd", 1, "2001:db8:1:2::/64"),   # IPv6: one bucket per /64
    (P, "2001:db8:1:2:1111:2222:3333:4444", 1, "2001:db8:1:2::/64"),
    (P, "::ffff:203.0.113.9", 1, "203.0.113.9"),               # IPv4-mapped folds to IPv4
    ("testclient", None, 0, "testclient"),                      # non-IP peer (unix socket, test client) kept as is
    (None, None, 0, "unknown"),
])
def test_resolve_client_ip(peer, xff, hops, expected):
    assert resolve_client_ip(peer, xff, hops) == expected


@pytest.fixture()
def configure():
    reset_limits()

    def _apply(**kw):
        defaults = {"rate_limit": "3/minute", "rate_limit_heavy": "3/minute", "auth_fail_limit": "3/minute"}
        app.dependency_overrides[get_settings] = lambda: Settings(**{**defaults, **kw})
        get_settings.cache_clear()  # client_ip / the access log read the cached settings

    yield _apply
    app.dependency_overrides.pop(get_settings, None)
    get_settings.cache_clear()


def _bom(client, xff):
    return client.post("/v1/bom", json={"panels": []}, headers={"X-Forwarded-For": xff}).status_code


def test_spoofed_header_cannot_dodge_the_limit_without_trusted_proxies(client, configure, monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "0")
    configure()
    codes = [_bom(client, f"203.0.113.{i}") for i in range(6)]  # every request claims a different client
    assert codes == [200, 200, 200, 429, 429, 429]


def test_spoofed_left_entry_cannot_dodge_the_limit_behind_one_proxy(client, configure, monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")
    configure(trusted_proxy_hops=1)
    codes = [_bom(client, f"203.0.113.{i}, 198.51.100.77") for i in range(6)]  # proxy appended the same real client
    assert codes == [200, 200, 200, 429, 429, 429]
    assert _bom(client, "1.1.1.1, 198.51.100.88") == 200  # a different real client has its own bucket


def test_login_throttle_survives_header_spoofing(client, configure, monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")
    configure(trusted_proxy_hops=1, auth_provider="local", local_users="a:b", jwt_secret="s" * 40,
              rate_limit="1000/minute")
    codes = [client.post("/v1/auth/login", json={"username": "a", "password": f"x{i}"},
                         headers={"X-Forwarded-For": f"9.9.9.{i}, 198.51.100.77"}).status_code for i in range(6)]
    assert codes == [401, 401, 401, 429, 429, 429]
