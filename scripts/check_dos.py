r"""Proves the two denial-of-service protections against a RUNNING API (run it against the old and the new code to
see the difference). Exit code 0 = every protection holds.

  R9   checks happen BEFORE the request body is read
         a. no credentials + malformed JSON  -> 401 (a 422 means the body was parsed before authentication)
         b. no credentials + a 1.9 MB body announced -> refused (401) while the body has NOT arrived yet
         c. an authenticated client that trickles its body in is cut off (408) instead of holding a connection
  R10  nesting stays available when someone floods it
         a. one user firing many nestings at once does not starve a second user
         b. repeating an identical nesting is answered from the cache (fast), not recomputed

Easiest on Windows:   .\scripts\dev\dos-demo.ps1   (starts the API with the right settings, runs this, stops it).
By hand: start the API in ANOTHER terminal as in .env.example (AUTH_PROVIDER=local, USER_AUTH_REQUIRED=true); the
default limits are fine, and --body-timeout must match its BODY_READ_TIMEOUT_S (15 unless you changed it; a quick
demonstration: BODY_READ_TIMEOUT_S=3 and --body-timeout 3).
then:   python scripts/check_dos.py --api http://127.0.0.1:8000
(accounts: --attacker demo:demo-local-2026 --honest alberto:alberto-local-2026, the ones in .env.example)
"""
import argparse
import concurrent.futures as cf
import json
import secrets
import socket
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

FAILS = 0


def call(api, path, token=None, body=None, raw=None, timeout=60):
    headers = {"content-type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(api + path, data=data, headers=headers, method="POST" if data is not None else "GET")
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
            return r.status, time.perf_counter() - start
    except urllib.error.HTTPError as e:
        e.read()
        return e.code, time.perf_counter() - start
    except OSError:  # includes URLError: a server refusing a huge body early may close while we are still sending
        return None, time.perf_counter() - start


def check(name, ok, detail=""):
    global FAILS
    FAILS += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")


def login(api, cred):
    user, pwd = cred.split(":", 1)
    req = urllib.request.Request(api + "/v1/auth/login", data=json.dumps({"username": user, "password": pwd}).encode(),
                                 headers={"content-type": "application/json"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=15).read())["accessToken"]
    except urllib.error.HTTPError as e:
        hint = {401: "wrong username / password: use the accounts of LOCAL_USERS (--attacker / --honest)",
                404: "this API has no login (AUTH_PROVIDER=local is needed for this check)"}.get(e.code, "")
        sys.exit(f"Login of {user!r} failed: HTTP {e.code}. {hint}")


def require_api(api):
    """A clear message instead of a stack trace when nothing is listening."""
    try:
        urllib.request.urlopen(api + "/health", timeout=5).read()
    except OSError as e:
        sys.exit(f"Cannot reach the API at {api} ({e.__class__.__name__}).\n"
                 "Start it in ANOTHER terminal first (this check only talks to a running server), or let\n"
                 "scripts\\dev\\dos-demo.ps1 start it with the right settings and run this check for you.")


RUN = secrets.token_hex(4)  # every run builds designs nobody has submitted before (see heavy())


def heavy(seed, n=500):
    # 500 small pieces: about a second of nesting. `seed` makes designs differ (use values that are not multiples of 50:
    # the sizes repeat every 50) so the cache cannot help
    # the names carry RUN: the server caches nestings by content (10 min), so designs reused between two runs would
    # be answered from its cache and prove nothing
    return {"panels": [
        {"id": f"p{i}", "name": f"p{i}-{RUN}-{seed}", "width": 10 + (i * 7 + seed) % 50, "height": 10 + (i * 13) % 50,
         "thickness": 18, "material": "Melamine White 18mm"} for i in range(n)]}


def early_refusal(api, wait_s=3.0):
    """Announces a 1.9 MB body, sends 1 KB of it and listens. A server that checks credentials first answers at once;
    one that reads the body first sits waiting for the other 1.9 MB. Measures the SERVER's order of work, not the
    speed of this machine's network stack (timing ratios were unreliable on Windows loopback)."""
    u = urlparse(api)
    s = socket.create_connection((u.hostname, u.port or 80), timeout=wait_s + 5)
    head = (f"POST /v1/bom HTTP/1.1\r\nHost: {u.netloc}\r\nContent-Type: application/json\r\n"
            "Content-Length: 1900000\r\n\r\n").encode()
    s.sendall(head + b'{"panels":[],"pad":"' + b"x" * 1000)
    start = time.perf_counter()
    s.settimeout(wait_s)
    try:
        data = s.recv(4096)
        status = int(data.split(b" ", 2)[1]) if data.startswith(b"HTTP/") else None
    except (TimeoutError, OSError, ValueError):
        status = None
    finally:
        s.close()
    return status, time.perf_counter() - start


def slow_body(api, token, trickle_s, wait_s):
    """Sends valid headers + 1 body byte per second; returns (status, seconds until the server answered or gave up)."""
    u = urlparse(api)
    s = socket.create_connection((u.hostname, u.port or 80), timeout=wait_s + 5)
    body = b'{"panels":[]}' + b" " * 40
    head = (f"POST /v1/bom HTTP/1.1\r\nHost: {u.netloc}\r\nContent-Type: application/json\r\n"
            f"Authorization: Bearer {token}\r\nContent-Length: {len(body)}\r\n\r\n").encode()
    s.sendall(head)
    start = time.perf_counter()
    s.settimeout(0.2)
    sent = 0
    while time.perf_counter() - start < wait_s:
        try:
            data = s.recv(4096)
            if data:
                return int(data.split(b" ", 2)[1]), time.perf_counter() - start
        except TimeoutError:
            pass
        if sent < len(body) and time.perf_counter() - start >= sent * trickle_s:
            s.sendall(body[sent:sent + 1])
            sent += 1
    return None, time.perf_counter() - start


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--attacker", default="demo:demo-local-2026")
    ap.add_argument("--honest", default="alberto:alberto-local-2026")
    ap.add_argument("--flood", type=int, default=8, help="simultaneous nestings the attacker fires")
    ap.add_argument("--body-timeout", type=float, default=15.0,
                    help="the server's BODY_READ_TIMEOUT_S (default 15; scripts/dev/dos-demo.ps1 runs it with 3)")
    a = ap.parse_args()
    api = a.api
    require_api(api)
    bad, good = login(api, a.attacker), login(api, a.honest)

    # ---------------- R9
    status, _ = call(api, "/v1/bom", raw=b"{not json")
    check("R9a no credentials + malformed JSON is refused as unauthenticated", status == 401, f"got {status}")

    status, secs = early_refusal(api)
    check("R9b a 1.9 MB body without credentials is refused before it has arrived", status == 401 and secs < 1.5,
          f"got {status} after {secs:.2f} s with only 1 KB of the body sent" if status else
          f"no answer within {secs:.1f} s: the server is waiting for the whole body before checking who is calling")

    status, secs = slow_body(api, good, trickle_s=1.0, wait_s=a.body_timeout + 4)
    check("R9c a body that trickles in is cut off with 408", status == 408 and secs < a.body_timeout + 2,
          f"got {status} after {secs:.1f} s (--body-timeout {a.body_timeout:g} s must equal the server's"
          " BODY_READ_TIMEOUT_S)")

    # ---------------- R10
    with cf.ThreadPoolExecutor(a.flood + 2) as pool:
        flood = [pool.submit(call, api, "/v1/nesting", bad, heavy(i)) for i in range(a.flood)]
        time.sleep(0.4)  # the flood is in flight
        honest = pool.submit(call, api, "/v1/nesting", good, heavy(1001))
        flood_codes = sorted(f.result()[0] for f in flood)
        honest_code, honest_s = honest.result()
    served = flood_codes.count(200)
    check("R10a an honest user is served while another user floods nesting", honest_code == 200,
          f"honest got {honest_code} in {honest_s:.1f} s; flooder: {served} served of {a.flood}, "
          f"statuses {dict((c, flood_codes.count(c)) for c in sorted(set(flood_codes)))}")

    body = heavy(2003)
    first = call(api, "/v1/nesting", good, body)[1]
    second = call(api, "/v1/nesting", good, body)[1]
    check("R10b an identical nesting is answered from the cache", second < first / 3,
          f"first {first * 1000:.0f} ms, second {second * 1000:.0f} ms")

    print("\nALL PASS" if not FAILS else f"\n{FAILS} FAILED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
