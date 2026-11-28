"""Proves the two protections against RUNNING instances (run it before and after changing the settings).

  R7  shared counters : the limit holds across instances (needs RATE_LIMIT_STORAGE=redis://...)
  R8  spoofed client IP: a made-up X-Forwarded-For does not give a caller a fresh budget

Start the API with a small anonymous budget so the check is quick, e.g. RATE_LIMIT=5/minute, then:
    python scripts/check_limits.py --a http://localhost:8000 --b http://localhost:8001 --limit 5 [--hops 0|1]
Without --b only R8 is checked. Exit code 0 = both protections hold, 1 = something is open. Uses only a public,
rate-limited endpoint (/v1/auth/config: no credentials needed whatever the .env says); --path to use another.
--hops must match the instance's TRUSTED_PROXY_HOPS (the check then spoofs the way a client behind that many
trusted proxies can).
"""
import argparse
import sys
import time
import urllib.error
import urllib.request


def get(base: str, path: str, headers: dict[str, str]) -> int:
    req = urllib.request.Request(base + path, headers=headers)
    try:
        return urllib.request.urlopen(req, timeout=10).status
    except urllib.error.HTTPError as exc:
        return exc.code


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--a", required=True)
    ap.add_argument("--b")
    ap.add_argument("--limit", type=int, default=5, help="the anonymous per-minute budget the instances run with")
    ap.add_argument("--hops", type=int, default=0, help="TRUSTED_PROXY_HOPS of the instances")
    ap.add_argument("--window-s", type=int, default=60, help="the budget window in seconds (RATE_LIMIT=N/minute -> 60)")
    ap.add_argument("--api-key")
    ap.add_argument("--path", default="/v1/auth/config", help="a public endpoint that is rate limited")
    a = ap.parse_args()
    base_headers = {"X-API-Key": a.api_key} if a.api_key else {}
    path = a.path
    failures = 0

    # ---- R8: every request claims a different client. A sound server still sees ONE caller and refuses after the
    # budget.
    def spoofed(i: int) -> dict[str, str]:
        client = f"203.0.113.{i % 250 + 1}"
        proxies = ", 198.51.100.77" * a.hops  # what the trusted proxies would append for the real caller
        return {**base_headers, "X-Forwarded-For": client + proxies}

    codes = [get(a.a, path, spoofed(i)) for i in range(a.limit * 2 + 2)]
    accepted = codes.count(200)
    if accepted == 0:
        print(f"R8 INCONCLUSIVE: the caller's budget was already spent (wait {a.window_s} s and rerun)  {codes}")
        return 1
    ok = accepted <= a.limit
    verdict = "PASS (one caller, one budget)" if ok else "FAIL (a made-up IP gets a fresh budget)"
    print(f"R8 spoofed X-Forwarded-For x{len(codes)}: {accepted} accepted (budget {a.limit}): {verdict}")
    failures += 0 if ok else 1

    # ---- R7: same caller, requests alternate between two instances; the 429 must come after `limit` accepted in TOTAL.
    if a.b:
        print(f"R7 waiting {a.window_s + 1} s for the caller's window to reset...")
        time.sleep(a.window_s + 1)
        ident = spoofed(0)  # the same caller on every request
        accepted = 0
        for i in range(a.limit * 3):
            code = get(a.a if i % 2 == 0 else a.b, path, ident)
            if code == 200:
                accepted += 1
            elif code == 429:
                break
        ok = 0 < accepted <= a.limit
        verdict = "PASS (shared counter)" if ok else "FAIL (each instance counts alone: set RATE_LIMIT_STORAGE=redis://...)"
        print(f"R7 alternating A/B: {accepted} accepted before the first 429 (budget {a.limit}): {verdict}")
        failures += 0 if ok else 1
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
