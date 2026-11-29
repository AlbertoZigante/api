"""R7: shared counters, and what happens when the shared storage fails."""
import os

import pytest
from limits import parse
from limits.storage import storage_from_string
from limits.strategies import MovingWindowRateLimiter

from app import ratelimit
from app.config import Settings, get_settings
from app.main import app
from app.ratelimit import reset_limits


@pytest.fixture()
def tight():
    reset_limits()
    app.dependency_overrides[get_settings] = lambda: Settings(rate_limit="3/minute", rate_limit_heavy="3/minute")
    yield
    app.dependency_overrides.pop(get_settings, None)


def test_storage_failure_degrades_to_per_process_counting_not_500_not_open(client, tight, monkeypatch, caplog):
    def boom(*a, **k):
        raise ConnectionError("redis is down")

    monkeypatch.setattr(ratelimit.limiter.limiter, "hit", boom)
    monkeypatch.setattr(ratelimit.limiter.limiter, "get_window_stats", boom)
    monkeypatch.setattr(ratelimit, "_last_warning", float("-inf"))
    with caplog.at_level("WARNING"):
        codes = [client.post("/v1/bom", json={"panels": []}).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]  # still limiting
    assert "rate_limit_storage_failed" in caplog.text
    assert caplog.text.count("rate_limit_storage_failed") == 1  # one warning per minute, not one per request


def test_a_429_from_the_fallback_still_carries_retry_after(client, tight, monkeypatch):
    def boom(*a, **k):
        raise ConnectionError("down")

    monkeypatch.setattr(ratelimit.limiter.limiter, "hit", boom)
    monkeypatch.setattr(ratelimit.limiter.limiter, "get_window_stats", boom)
    for _ in range(3):
        client.post("/v1/bom", json={"panels": []})
    r = client.post("/v1/bom", json={"panels": []})
    assert r.status_code == 429 and 1 <= int(r.headers["Retry-After"]) <= 60


@pytest.mark.skipif(not os.environ.get("TEST_REDIS_URL"), reason="set TEST_REDIS_URL=redis://localhost:6379/15")
def test_two_processes_share_one_counter_through_redis():
    url = os.environ["TEST_REDIS_URL"]
    a = MovingWindowRateLimiter(storage_from_string(url))  # "instance A"
    b = MovingWindowRateLimiter(storage_from_string(url))  # "instance B"
    a.storage.reset()
    item = parse("3/minute")
    results = [a.hit(item, "t", "x"), b.hit(item, "t", "x"), a.hit(item, "t", "x"), b.hit(item, "t", "x")]
    assert results == [True, True, True, False]  # 4th hit refused although it came from the other instance
    a.storage.reset()
