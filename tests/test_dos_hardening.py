"""R9 (checks before the body is read) and R10 (fair, bounded, cached nesting)."""
import asyncio
import json
import time

import httpx
import jwt
import pytest

from app.concurrency import FairAdmission, SlotLimiter
from app.config import Settings, get_settings
from app.errors import ApiError
from app.main import app
from app.ratelimit import reset_limits
from app.resultcache import ResultCache

SECRET = "s" * 40
USERS = "alberto:pw-a:pro:admin,demo:pw-d:free,demo2:pw-e:free"
AUTH = dict(auth_provider="local", local_users=USERS, jwt_secret=SECRET, user_auth_required=True,
            rate_limit="100000/minute", rate_limit_heavy="100000/minute", auth_fail_limit="100000/minute")


@pytest.fixture()
def configure(client):
    reset_limits()

    def _apply(**kw):
        app.dependency_overrides[get_settings] = lambda: Settings(**{**AUTH, **kw})
        get_settings.cache_clear()

    _apply()
    yield _apply
    app.dependency_overrides.pop(get_settings, None)
    get_settings.cache_clear()


def token(client, user, pwd):
    return client.post("/v1/auth/login", json={"username": user, "password": pwd}).json()["accessToken"]


def asgi_post(path, headers, chunks, *, never_read=False, delay=0.0):
    """Drive the app at the ASGI level: lets a test see WHETHER and WHEN the body is read."""
    reads = []
    sent = []
    queue = list(chunks)

    async def receive():
        reads.append(time.monotonic())
        if never_read:
            raise AssertionError("the body was read")
        if delay:
            await asyncio.sleep(delay)
        if queue:
            body = queue.pop(0)
            return {"type": "http.request", "body": body, "more_body": bool(queue)}
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "path": path,
             "raw_path": path.encode(), "query_string": b"", "root_path": "", "scheme": "http", "server": ("t", 80),
             "client": ("203.0.113.5", 1234), "app": app, "state": {},
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    asyncio.run(app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], (json.loads(body) if body else None), len(reads)


JSON = {"content-type": "application/json"}


# ------------------------------------------------------------------ R9
def test_unauthenticated_caller_is_refused_without_the_body_being_read(configure):
    status, body, reads = asgi_post("/v1/bom", {**JSON, "content-length": "20"}, [b'{"panels":[]}'], never_read=True)
    assert status == 401 and body["code"] == "unauthorized" and reads == 0


def test_malformed_json_without_credentials_is_401_not_422(client, configure):
    r = client.post("/v1/bom", content=b"{not json", headers=JSON)
    assert r.status_code == 401  # before: 422, the body had been parsed first


def test_rate_limit_and_plan_are_enforced_before_the_body_is_read(client, configure):
    t = token(client, "demo", "pw-d")
    auth = {**JSON, "authorization": f"Bearer {t}"}
    configure(rate_limit="2/minute")
    assert [asgi_post("/v1/bom", auth, [b'{"panels":[]}'])[0] for _ in range(2)] == [200, 200]
    status, body, reads = asgi_post("/v1/bom", auth, [], never_read=True)
    assert status == 429 and body["code"] == "rate_limited" and reads == 0
    configure(entitlements_enabled=True, default_plan="free", plans_file="")
    reset_limits()
    # a plan that lacks the feature is refused from the headers alone
    from app.entitlements import DEFAULT_PLANS, Plan
    DEFAULT_PLANS["nofeatures"] = Plan("nofeatures", frozenset({"bom"}), {})
    try:
        configure(entitlements_enabled=True, default_plan="nofeatures")
        planless = jwt.encode({"sub": "x", "exp": int(time.time()) + 600}, SECRET, algorithm="HS256")  # no plan claim
        status, body, reads = asgi_post("/v1/nesting", {**JSON, "authorization": f"Bearer {planless}"}, [],
                                        never_read=True)
        assert status == 403 and body["code"] == "plan_required" and reads == 0
    finally:
        DEFAULT_PLANS.pop("nofeatures")


def test_a_request_is_counted_once_not_twice(client, configure):
    t = token(client, "demo", "pw-d")
    h = {"Authorization": f"Bearer {t}"}
    configure(rate_limit="3/minute")
    codes = [client.post("/v1/bom", json={"panels": []}, headers=h).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]  # the middleware and the dependency must not both count


def test_a_body_that_trickles_in_is_cut_off_with_408(client, configure):
    t = token(client, "demo", "pw-d")
    configure(body_read_timeout_s=0.3)
    status, body, _ = asgi_post("/v1/bom", {**JSON, "authorization": f"Bearer {t}"},
                                [b'{"panels"', b':[]}'], delay=0.2)  # 2 chunks x 0.2 s > 0.3 s
    assert status == 408 and body["code"] == "request_timeout"


def test_a_normal_body_is_not_affected_by_the_read_timeout(client, configure):
    t = token(client, "demo", "pw-d")
    status, body, _ = asgi_post("/v1/bom", {**JSON, "authorization": f"Bearer {t}"}, [b'{"panels":[]}'])
    assert status == 200


def test_other_routes_do_not_go_through_the_preflight(client, configure):
    assert client.get("/v1/catalog/materials").status_code == 200
    assert client.get("/health").status_code == 200


# ------------------------------------------------------------------ R10: admission policy
def run(coro):
    return asyncio.run(coro)


def test_one_user_cannot_hold_more_than_one_slot():
    async def go():
        adm, slots = FairAdmission(per_caller=1, per_ip=0, wait_s=0), SlotLimiter(4)
        t1 = await adm.acquire(slots, "user:a", "1.1.1.1")
        with pytest.raises(ApiError) as e:
            await adm.acquire(slots, "user:a", "1.1.1.1")
        assert e.value.code == "concurrent_limit" and e.value.status_code == 429
        t2 = await adm.acquire(slots, "user:b", "1.1.1.1")  # someone else is unaffected
        t1.release()
        t3 = await adm.acquire(slots, "user:a", "1.1.1.1")  # and the user can go again once finished
        for t in (t2, t3):
            t.release()
    run(go())


def test_many_accounts_from_one_ip_are_capped():
    async def go():
        adm, slots = FairAdmission(per_caller=1, per_ip=2, wait_s=0), SlotLimiter(8)
        a = await adm.acquire(slots, "user:a", "9.9.9.9")
        b = await adm.acquire(slots, "user:b", "9.9.9.9")
        with pytest.raises(ApiError) as e:
            await adm.acquire(slots, "user:c", "9.9.9.9")
        assert e.value.code == "concurrent_limit"
        c = await adm.acquire(slots, "user:d", "8.8.8.8")  # another network is fine
        for t in (a, b, c):
            t.release()
    run(go())


def test_a_flood_of_free_accounts_cannot_take_the_slots_a_paying_user_needs():
    async def go():
        adm, slots = FairAdmission(per_caller=1, per_ip=0, wait_s=0), SlotLimiter(4)
        free = [await adm.acquire(slots, f"user:f{i}", f"10.0.0.{i}", "free", 2) for i in range(2)]
        with pytest.raises(ApiError) as e:  # a third free user: the class is full although 2 slots are idle
            await adm.acquire(slots, "user:f3", "10.0.0.3", "free", 2)
        assert e.value.code == "busy" and e.value.status_code == 503
        pro = [await adm.acquire(slots, f"user:p{i}", f"10.1.0.{i}", "pro", None) for i in range(2)]  # still served
        for t in free + pro:
            t.release()
    run(go())


def test_a_short_burst_waits_for_a_slot_instead_of_failing():
    async def go():
        adm, slots = FairAdmission(per_caller=0, per_ip=0, wait_s=1.0), SlotLimiter(1)
        first = await adm.acquire(slots, "user:a", "1.1.1.1")
        asyncio.get_running_loop().call_later(0.2, first.release)
        started = time.monotonic()
        second = await adm.acquire(slots, "user:b", "2.2.2.2")  # waits ~0.2 s, then gets the slot
        assert 0.1 < time.monotonic() - started < 0.9
        second.release()
    run(go())


def test_waiting_gives_up_with_busy_and_leaks_nothing():
    async def go():
        adm, slots = FairAdmission(per_caller=1, per_ip=1, wait_s=0.15), SlotLimiter(1)
        holder = await adm.acquire(slots, "user:a", "1.1.1.1")
        with pytest.raises(ApiError) as e:
            await adm.acquire(slots, "user:b", "2.2.2.2")
        assert e.value.code == "busy"
        holder.release()
        holder.release()  # idempotent
        again = await adm.acquire(slots, "user:b", "2.2.2.2")  # b's counters were cleaned after the refusal
        again.release()
        assert adm._caller == {} and adm._ip == {} and adm._class == {} and slots.acquire()
    run(go())


def test_cancelled_waiter_leaks_nothing():
    async def go():
        adm, slots = FairAdmission(per_caller=1, per_ip=0, wait_s=5), SlotLimiter(1)
        holder = await adm.acquire(slots, "user:a", "1.1.1.1")
        waiter = asyncio.create_task(adm.acquire(slots, "user:b", "2.2.2.2"))
        await asyncio.sleep(0.1)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        holder.release()
        assert adm._caller == {} and adm._ip == {}
    run(go())


# ------------------------------------------------------------------ R10: result cache
def test_result_cache_lru_ttl_and_key():
    c = ResultCache(max_entries=2, ttl_s=0.2)
    k1, k2, k3 = (ResultCache.key([i], 3.0, 1) for i in (1, 2, 3))
    assert k1 != k2 and k1 == ResultCache.key([1], 3.0, 1)
    c.put(k1, "a")
    c.put(k2, "b")
    assert c.get(k1) == "a"  # k1 is now the most recent
    c.put(k3, "c")
    assert c.get(k2) is None and c.get(k1) == "a" and c.get(k3) == "c"  # k2 (least recent) was evicted
    time.sleep(0.25)
    assert c.get(k1) is None  # expired
    off = ResultCache(max_entries=0)
    off.put(k1, "x")
    assert off.get(k1) is None


class FakeRunner:
    def __init__(self):
        self.calls = 0
        self.gate = None

    async def run(self, rows, catalog, kerf, margin, timeout):
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        return []


def test_identical_nesting_requests_are_computed_once(client, configure):
    configure(auth_provider="none", local_users="", user_auth_required=False, jwt_secret="")
    fake = FakeRunner()
    old = (app.state.nesting_runner, app.state.nesting_cache)
    app.state.nesting_runner, app.state.nesting_cache = fake, ResultCache(8, 60)
    try:
        body = {"panels": [{"id": "A", "name": "A", "width": 400, "height": 700, "thickness": 18,
                            "material": "Melamine White 18mm"}]}
        assert client.post("/v1/nesting", json=body).status_code == 200
        assert client.post("/v1/nesting", json=body).status_code == 200
        assert fake.calls == 1
        body["panels"][0]["width"] = 401  # another design is another job
        assert client.post("/v1/nesting", json=body).status_code == 200 and fake.calls == 2
    finally:
        app.state.nesting_runner, app.state.nesting_cache = old


# ------------------------------------------------------------------ R10: end to end, concurrent
def test_flooding_user_cannot_starve_others_end_to_end(client, configure):
    """One user fires 6 nestings at once; only one runs, the rest are told to wait; a second user is served meanwhile."""
    a, b = token(client, "demo", "pw-d"), token(client, "demo2", "pw-e")
    fake = FakeRunner()
    saved = (app.state.nesting_runner, app.state.nesting_cache, app.state.nesting_admission, app.state.nesting_slots)
    app.state.nesting_runner, app.state.nesting_cache = fake, ResultCache(0)
    app.state.nesting_admission, app.state.nesting_slots = FairAdmission(1, 0, 0.0), SlotLimiter(4)
    body = {"panels": [{"id": "A", "name": "A", "width": 400, "height": 700, "thickness": 18,
                        "material": "Melamine White 18mm"}]}

    async def go():
        fake.gate = asyncio.Event()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            flood = [asyncio.create_task(c.post("/v1/nesting", json=body, headers={"Authorization": f"Bearer {a}"}))
                     for _ in range(6)]
            await asyncio.sleep(0.3)
            other = asyncio.create_task(c.post("/v1/nesting", json=body, headers={"Authorization": f"Bearer {b}"}))
            await asyncio.sleep(0.3)
            fake.gate.set()
            return [r.status_code for r in await asyncio.gather(*flood)], (await other).status_code

    try:
        flood_codes, other_code = run(go())
    finally:
        app.state.nesting_runner, app.state.nesting_cache, app.state.nesting_admission, app.state.nesting_slots = saved
    assert sorted(flood_codes) == [200, 429, 429, 429, 429, 429]
    assert other_code == 200
