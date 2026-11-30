# api

FastAPI backend — one of 3 repos: `site`, `3d_modeler`, `api`.
Stateless: catalog, BOM, nesting, joints, hardware plan and assembly plan served to the modeller, plus sign-in, plans and quotas. See `docs/ARCHITECTURE.md`.

## Run (PowerShell)
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
copy .env.example .env
uvicorn app.main:app --reload
pytest
```
Docs: http://localhost:8000/docs

## Endpoints
| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | liveness (open) |
| GET | `/v1/catalog/materials` | material catalog (replaces `public/data/materials.csv`) |
| POST | `/v1/bom` | RAW `{panels}` → resolved server-side → `{rows, materialSummary}` (contract 2) |
| POST | `/v1/nesting` | RAW `{panels, options}` → resolved server-side → `{bom, results, summary}` (contract 2) |
| GET | `/v1/version` | `{apiVersion, rulesVersion, contractVersion}` (open) |
| POST | `/v1/joints` | RAW `{panels}` → joints + collisions + feature joints (door hinges, drawer slides) — see `docs/JOINTS.md` |
| POST | `/v1/hardware-plan` | RAW `{panels}` → hinges / runners / fasteners + `unmatched` — see `docs/HARDWARE.md` |
| POST | `/v1/assembly` | RAW `{panels}` → ordered steps + clusters + tools — see `docs/ASSEMBLY.md` |
| GET | `/v1/auth/config` | how the client signs in (`{provider, loginEnabled, userAuthRequired, entitlementsEnabled}`; open) |
| POST | `/v1/auth/login` | `{username, password}` → `{accessToken, expiresIn, user}`; only with `AUTH_PROVIDER=local` (development) |
| GET | `/v1/auth/me` | identity, plan, roles, features and quota left of the current token |
| POST | `/v1/auth/logout` | ends the current session (token revoked) |
| POST | `/v1/admin/users/{sub}/revoke` | ends every session of a user; needs the `admin` role |

Every response carries `X-Rules-Version`. Errors are always `{"code": "<stable>", "detail": ...}`
Codes: 401 `invalid_api_key` `unauthorized` `invalid_credentials` `invalid_token` `token_expired` `token_revoked` · 403 `plan_required` `forbidden` ·
408 `request_timeout` · 413 `payload_too_large` · 422 `validation_error` · 429 `rate_limited` `quota_exceeded` `concurrent_limit` ·
500 `internal_error` · 503 `busy` `nesting_timeout` `auth_unavailable` (`not_implemented` 501 is declared in the contract; no route returns it today).

JSON is camelCase on the wire (same field names as the modeller).

## Contract & trust boundary
- Request bodies are validated and bounded (`app/schemas/limits.py`: max 500 panels, dimensions, coordinates,
  string lengths; body cap `MAX_BODY_BYTES`). NaN/Infinity rejected, duplicate ids and dangling constraints rejected.
- The rules chain takes the RAW panel graph (`app/schemas/panels.py`) and resolves it server-side; client-supplied
  joints/relations/positions are dropped, never trusted.
- `openapi.json` is the committed contract. After ANY schema/route change:
  `python scripts/export_openapi.py` and commit it (CI + `tests/test_openapi_snapshot.py` fail otherwise).
  The modeller generates its TS types from it (`npm run api:types` in 3d_modeler).
- Quality gates: `ruff check .`, `mypy`, `pytest`.

## Constraint resolver
`app/services/resolve.py` ports the modeller's `resolveConstraints` (the server resolves the RAW graph itself). Scope,
failure handling, deliberate differences and how it is verified (goldens + the frozen 703-design JS corpus) are
in `docs/RESOLVER.md`.

## Joint detection
`app/services/joints.py` ports `detectJoints` / `detectFeatureJoints`; `POST /v1/joints` resolves the RAW graph itself and
returns contact joints, collisions and door-hinge / drawer-slide joints. Scope, thresholds and verification: `docs/JOINTS.md`.

## Architecture
Who does what, code layout, how it is tested, how to change a rule: `docs/ARCHITECTURE.md`. Migration record: `docs/MIGRATION.md`.

## Security
API key and / or per-user JWT (optionally required: `USER_AUTH_REQUIRED`), plans, daily quotas, roles, session revocation, rate limits
(Redis-shareable), checks before the body is read, fair nesting admission, structured logs: `docs/SECURITY.md`.
`ENV=production` refuses to start without auth configured and refuses `AUTH_PROVIDER=local`.
`.env.example` carries development-only test accounts and a sample `JWT_SECRET`: never reuse them on a reachable host.

## Assembly plan
`app/rules/assembly/` ports `engine/assembly/*` + `engine/ergonomics.js`; `POST /v1/assembly` resolves, detects joints,
plans hardware and returns ordered `steps`, `clusters`, `toolsSummary` — see `docs/ASSEMBLY.md`.

## Hardware plan
`app/rules/hardware.py` (catalogs + selectors) and `app/services/hardware.py` (orchestration) port `engine/hardware.js`;
`POST /v1/hardware-plan` resolves the RAW graph and computes the joints itself. Rules, boundaries and verification:
`docs/HARDWARE.md`.

## Golden fixtures + parity with the original JS engine
`tests/test_golden.py` runs every (stage x design) of the frozen goldens (`tests/golden_harness.py`):
BOM and nesting must equal the ORIGINAL JS engine's output (`legacyBom/legacyNesting.json`, produced by the modeller's
`npm run golden:legacy` from the pre-migration code). All eight stages (bom, nesting, resolved, joints,
featureJoints, hardware, sequence, assembly) are ported and compared; no xfail is left. The run prints a per-stage report.

Nesting guard rails (`NESTING_TIMEOUT_S`, `MAX_CONCURRENT_NESTINGS`, per-user / per-IP admission, result cache -> `503 nesting_timeout` / `503 busy` / `429 concurrent_limit`), the
decision to keep the guillotine port instead of rectpack, and the invariant tests are in `docs/NESTING.md`.

`GET /v1/catalog/materials` sends an `ETag` + `Cache-Control: no-cache`; `If-None-Match` -> 304.
`tests/golden/<design>/` = frozen output of the original JS engine (the contract the Python rules must keep) + BOM/nesting baselines;
`tests/golden/corpus.jsonl.gz` = 703 more designs. Intentional rule change: `python scripts/update_golden.py` (see `docs/ARCHITECTURE.md`).

## Structure
```
app/main.py config.py middleware.py preflight.py errors.py logs.py deps.py clientip.py   app factory + cross-cutting
app/auth.py identity.py entitlements.py revocation.py ratelimit.py                          who (auth, issuer), what (plans, quotas, roles), sessions, limits
app/concurrency.py nesting_runner.py resultcache.py                                        nesting admission, worker processes, result cache
app/routers/           health, meta, auth, admin, catalog, bom, nesting, engine (joints, hardware-plan, assembly)
app/services/          bom, nesting, resolve, geometry, joints, hardware  (pure logic, no FastAPI)
app/rules/             hardware.py, assembly/, collation.py, js.py; RULES_VERSION / CONTRACT_VERSION
app/schemas/           pydantic models = the contract
app/catalog/           loader + data/materials.csv
scripts/               export_openapi, export_steps_fixtures, update_golden, issue_token, loadtest, bench_nesting,
                       check_authz, check_dos, check_limits, dev/ (PowerShell demos, fake_redis)
tests/                 goldens, frozen corpus, unit, contract, security, runtime (docs/ARCHITECTURE.md)
docs/                  ARCHITECTURE MIGRATION SECURITY RESOLVER JOINTS HARDWARE ASSEMBLY NESTING
Dockerfile             container deploy (reads $PORT)
```

## Deploy
Any container host (Fly.io, Render, Cloud Run): build the `Dockerfile`, set env vars from `.env.example`
(`CORS_ORIGINS` = site + modeller origins, `API_KEYS` for beta, `JWT_*` + `USER_AUTH_REQUIRED` for sign-in, `RATE_LIMIT_STORAGE` / `REVOCATION_STORE` on Redis,
`TRUSTED_PROXY_HOPS` for your host, `ENTITLEMENTS_ENABLED`). Custom domain e.g. `api.<domain>`.
