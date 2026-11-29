# Security: authentication, rate limits, logs (phase 11)

## Authentication (`app/auth.py`)
Every `/v1/*` route requires a credential once any is configured; `/health` and `/v1/version` stay open (platform probes).

| setting | meaning |
|---|---|
| `API_KEYS=k1,k2` | **beta gate**: `X-API-Key`. In a browser build the key is visible to anyone: it keeps casual traffic out, it is not an identity |
| `JWT_SECRET` (HS256, >= 32 chars) or `JWT_PUBLIC_KEY` (RS256/ES256...) | **per-user**: `Authorization: Bearer <jwt>` from Supabase / Auth0 / `scripts/issue_token.py` |
| `JWT_ALGORITHMS`, `JWT_AUDIENCE`, `JWT_ISSUER`, `JWT_LEEWAY_S` | algorithm allow-list (ONE family), required `aud` / `iss` when set, clock skew (default 10 s) |
| `ENV=production` | the app **refuses to start** without `API_KEYS` or a JWT key; `/docs` and `/openapi.json` are off unless `DOCS_ENABLED=true` |

Either credential works when both are configured; a credential that is **presented and invalid is always a 401** (no silent fallback).
`exp` and `sub` are mandatory. Errors (envelope `{code, detail}`, `WWW-Authenticate: Bearer`):
`invalid_api_key`, `unauthorized` (nothing presented), `invalid_token`, `token_expired`. Details never echo the token / key.

Protections, each with a test (`tests/test_auth.py`): `alg: none`, wrong signature, **algorithm confusion** (RSA public key used as an HMAC
secret), mixed symmetric / asymmetric config refused at startup, short HS secrets refused, oversized tokens, missing / wrong
`aud` / `iss`, constant-time key comparison, brute-force throttle (`AUTH_FAIL_LIMIT`, default 20 failures / minute / IP, then 429; a correct credential still works).

## Rate limits (`app/ratelimit.py`, slowapi's limiter + `limits` moving window)
`RATE_LIMIT` (default **60/minute**) is one bucket per caller across all `/v1` routes; `/v1/nesting` also spends `RATE_LIMIT_HEAVY`
(default 10/minute). Caller = user (`sub`), else API key (hash), else client IP. 429 -> `{code: "rate_limited"}` + `Retry-After`
(exposed to the browser). Failed authentications do not spend the caller's budget. Counters are **per process**: with several instances use
`RATE_LIMIT_STORAGE=redis://...`. Behind a proxy the client IP comes from `X-Forwarded-For` through `TRUSTED_PROXY_HOPS` (see "Client IP and rate-limit storage").

## Nesting does not starve the server (`app/nesting_runner.py`)
Nesting is CPU-bound Python. In a thread it holds the GIL and the event loop (health, auth, cheap routes) stalls; in the loadtest
(`scripts/loadtest.py`, 16 clients on 1 core) `/health` p95 was ~290 ms and `/v1/bom` p95 ~950 ms. The default `NESTING_EXECUTOR=process`
runs it in `MAX_CONCURRENT_NESTINGS` pre-warmed worker processes (lower priority): `/health` p95 ~130 ms, `/v1/bom` ~140 ms in the same
run. The cooperative deadline runs inside the worker; a hard timeout (1.5 x budget + 1 s) kills the workers and starts new ones; a dead
worker is a retryable `503 busy`.

## Logs (`app/logs.py`, `AccessLogMiddleware`)
One JSON line per request on stdout: `requestId` (accepted from `X-Request-ID` when `[A-Za-z0-9._-]{1,64}`, else generated, echoed back),
method, path (**no query string**), status, ms, client IP, `caller` (`user:<sub>` / `api_key:<hash12>` / `anonymous:<ip>`), `authError`.
Never bodies, tokens, or keys. Unhandled exceptions: stack trace in the log with the request id, a generic `{code: "internal_error"}` to the client.

## Verification
`tests/test_auth.py` (41), `tests/test_rate_limit.py` (15), `tests/test_nesting_runner.py` (6 + the existing nesting suite),
`python scripts/loadtest.py` (CI: fails when `/health` p95 / max or `/v1/bom` p95 exceed their budgets, or a nesting call ends in anything but 200 / 503 / 429).


## User sign-in

- The API only VERIFIES bearer tokens (`app/auth.py`); WHO ISSUES them is pluggable (`app/identity.py`).
- `USER_AUTH_REQUIRED=true`: BOM, nesting, joints, hardware plan and assembly need a USER token (an API key alone is a 401
  `unauthorized`). The material catalog, `/v1/version` and `/v1/auth/config` stay public, so the modeller itself is free.
- `AUTH_PROVIDER=local` (development only, refused with `ENV=production`): `POST /v1/auth/login` checks `LOCAL_USERS` and
  signs an HS256 token with `JWT_SECRET` (`TOKEN_TTL_S`, default 1 h). Failures are generic (`invalid_credentials`) and
  throttled per IP (`AUTH_FAIL_LIMIT`). Passwords are never logged.
- `GET /v1/auth/config` tells a client which mode is active; `GET /v1/auth/me` validates a stored session.
- Real service later: `AUTH_PROVIDER=none` + `USER_AUTH_REQUIRED=true` + `JWT_PUBLIC_KEY` / `JWT_ALGORITHMS` / `JWT_ISSUER` /
  `JWT_AUDIENCE`. The client signs in against that service and hands the token to the modeller's auth adapter.
- Not covered yet (needs the real service): registration, password reset, token refresh, revocation, roles / plans.


## Client IP and rate-limit storage

**Client IP (`app/clientip.py`).** The limiter, the login-failure throttle and the access log all use one rule. The app does
not let uvicorn rewrite the client address (`--no-proxy-headers`): with `FORWARDED_ALLOW_IPS=*` uvicorn takes the LEFT-most
`X-Forwarded-For` entry, which the client writes itself (measured: a made-up header gave every request a fresh budget and
defeated the login throttle). The app trusts only the LAST `TRUSTED_PROXY_HOPS` entries, the ones appended by proxies we operate or rent:
`0` nothing in front (default; header ignored), `1` Cloud Run / Render / Fly / Railway / one load balancer, `2` Cloudflare + platform.
Set it from the platform's documentation, not by guessing. IPv6 clients share one bucket per /64.

**Counters (`app/ratelimit.py`).** `memory://` counts per process (a restart forgets, N instances = N x the limit). With 2+ instances
use `RATE_LIMIT_STORAGE=redis://...` (`pip install ".[redis]"`). If Redis fails at runtime the API neither returns 500s nor goes
open: it counts per process and logs `rate_limit_storage_failed` once a minute.

**Proof.** `python scripts/check_limits.py --a URL [--b URL2] --limit N` against running instances (see the script header);
`scripts/dev/limits-demo.ps1` runs the whole local demonstration. Tests: `tests/test_client_ip.py`, `tests/test_ratelimit_storage.py`
(set `TEST_REDIS_URL=redis://localhost:6379/15` to include the real-Redis test).


## Plans, quotas, roles, revocation

Authentication says WHO; this section says WHAT they may do and lets the server end a session before the token expires.

- **Plan** (`app/entitlements.py`): the signed token carries a plan claim (`JWT_PLAN_CLAIM`); each plan lists the features it
  includes (`bom`, `joints`, `hardware_plan`, `assembly`, `nesting`). A feature the plan lacks is `403 plan_required`.
  Unknown or malformed plan claims get `DEFAULT_PLAN`, never more. Plans are built in (`free`, `pro`) or loaded from `PLANS_FILE`.
- **Quota**: a plan may cap a feature per day (`"nesting": "5/day"`), counted per user in the same storage as the rate limits
  (Redis when configured). Over the cap: `429 quota_exceeded` with `Retry-After`. `GET /v1/auth/me` shows what is left.
  A request counts when it is accepted for processing, also if it then fails validation.
- **Role**: `admin` in the roles claim opens `/v1/admin/*`. No token, no role: administration is never open by default.
- **Revocation** (`app/revocation.py`): `POST /v1/auth/logout` ends this session; `POST /v1/admin/users/{sub}/revoke` ends every
  session a user has had so far (a new login works). Checked on every request. If the store is unreachable the request is
  refused (`503 auth_unavailable`), never allowed. `memory` store = one process; `redis://` is needed with 2+ instances.
- **Claims are only as fresh as the token**: a plan change reaches the user at their next token (default 1 h); revoke the user to
  force it now. A real service can also be looked up per request instead: replace `entitlement_for`.
- **Real identity service later**: set `JWT_PLAN_CLAIM` / `JWT_ROLES_CLAIM` to where it puts them. Nothing else changes.
- Proof: `python scripts/check_authz.py --api URL`; tests `tests/test_entitlements.py`.


## Checks before the body, fair nesting

**Before the body (`app/preflight.py`).** FastAPI reads and JSON-decodes a request body before it runs the route's dependencies.
Measured on the old code: malformed JSON without credentials answered 422 (not 401), and a 1.9 MB body cost 5-12x a tiny one.
For the POST routes that carry a design, a middleware now does, from the headers alone: authenticate, rate-limit, plan and
quota. A refusal is answered without reading the body. Then the body must arrive within `BODY_READ_TIMEOUT_S` (408
`request_timeout`), so a client that trickles bytes cannot hold a connection. The route dependencies stay as a second line and
skip what the middleware already counted. Side effect: a client uploading a very large body to a refusing server may see the
connection closed instead of the 401 (normal designs are far smaller than the socket buffer and get the 401).

**Fair nesting (`app/concurrency.py FairAdmission`, `app/resultcache.py`).** Per instance, on top of `MAX_CONCURRENT_NESTINGS`:
`NESTING_PER_USER` (429 `concurrent_limit`), `NESTING_PER_IP` (many accounts from one place), a per-plan slot share
(`nesting_slots`, so free accounts together cannot take the slots paid users need), and a short wait (`NESTING_QUEUE_WAIT_S`)
instead of an instant 503. An identical nesting is answered from a small LRU cache without taking a slot. What this does NOT
stop: many accounts from many networks that each stay within their share. That needs friction where accounts are created
(email verification, CAPTCHA, invitation) in the identity service, and more instances: it cannot be solved inside this API.
Another known limit: the hard timeout kills the whole worker pool, so a job that ignores its deadline fails the nestings that
run at that moment (they get 503 `busy` and retry).

**Proof.** `python scripts/check_dos.py --api URL` (5 checks; the old code fails all 5), tests `tests/test_dos_hardening.py`.
`scripts/loadtest.py` switches the cache and the per-user / per-IP caps off to keep measuring the worker pool.
