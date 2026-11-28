"""Walks through the authorization rules against a RUNNING API and prints PASS / FAIL for each (exit 1 on any FAIL).

Start the API with the example test accounts (.env.example), entitlements on:
    AUTH_PROVIDER=local  USER_AUTH_REQUIRED=true  ENTITLEMENTS_ENABLED=true  JWT_SECRET=<32+ chars>
    LOCAL_USERS=alberto:alberto-local-2026:pro:admin,demo:demo-local-2026:free
    (a plan name must exist: built-in 'free' and 'pro', or the ones in PLANS_FILE)
    python scripts/check_authz.py --api http://localhost:8000

Checks: plan + quota (free: 5 nesting runs a day), per-user budgets, roles (admin only), sign-out, admin revoke.
Needs the 'free' plan's nesting quota to be fresh: rerun after a restart (in-memory counters) or after the window
resets.
"""
import argparse
import json
import sys
import urllib.error
import urllib.request

FAILS = 0


def call(api, method, path, token=None, body=None):
    headers = {"content-type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
    req = urllib.request.Request(api + path, method=method, headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, (json.loads(raw) if raw else None)


def check(name, ok, detail=""):
    global FAILS
    FAILS += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'}  {name}{('  -> ' + str(detail)) if not ok and detail else ''}")


def login(api, user, pwd):
    status, body = call(api, "POST", "/v1/auth/login", body={"username": user, "password": pwd})
    return body["accessToken"] if status == 200 else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://localhost:8000")
    ap.add_argument("--password-suffix", default="-local-2026")
    a = ap.parse_args()
    api = a.api
    panels: dict = {"panels": []}
    demo, admin = login(api, "demo", "demo" + a.password_suffix), login(api, "alberto", "alberto" + a.password_suffix)
    check("login demo / alberto", bool(demo and admin))
    if not (demo and admin):
        return 1

    st, me = call(api, "GET", "/v1/auth/me", demo)
    check("demo is on the free plan with a nesting quota", st == 200 and me["plan"] == "free" and me["quotas"], me)
    limit = next((q["limit"] for q in me["quotas"] if q["feature"] == "nesting"), 5)

    codes = [call(api, "POST", "/v1/nesting", demo, panels)[0] for _ in range(limit + 1)]
    check(f"free: {limit} nesting runs allowed, the next one is refused", codes == [200] * limit + [429], codes)
    st, body = call(api, "POST", "/v1/nesting", demo, panels)
    check("refusal says quota_exceeded", st == 429 and body["code"] == "quota_exceeded", body)
    check("another feature of the same user still works", call(api, "POST", "/v1/bom", demo, panels)[0] == 200)
    check("another user has their own budget", call(api, "POST", "/v1/nesting", admin, panels)[0] == 200)

    st, body = call(api, "POST", "/v1/admin/users/local:demo/revoke", demo)
    check("a plain user cannot use the admin endpoint (403)", st == 403 and body["code"] == "forbidden", body)
    check("no token -> 401", call(api, "POST", "/v1/admin/users/local:demo/revoke")[0] == 401)

    second = login(api, "demo", "demo" + a.password_suffix)
    check("sign-out ends this session on the server", call(api, "POST", "/v1/auth/logout", demo)[0] == 204)
    st, body = call(api, "POST", "/v1/bom", demo, panels)
    check("the signed-out token is refused (revoked)", st == 401 and body["code"] == "token_revoked", body)
    check("another session of the same user still works", call(api, "POST", "/v1/bom", second, panels)[0] == 200)

    check("admin revokes the user", call(api, "POST", "/v1/admin/users/local:demo/revoke", admin)[0] == 204)
    st, body = call(api, "POST", "/v1/bom", second, panels)
    check("every session of that user is gone", st == 401 and body["code"] == "token_revoked", body)
    check("the admin is untouched", call(api, "POST", "/v1/bom", admin, panels)[0] == 200)

    print("\nALL PASS" if not FAILS else f"\n{FAILS} FAILED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
