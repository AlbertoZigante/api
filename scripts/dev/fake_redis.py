"""A Redis-compatible server written in Python, for machines without Docker / Redis (the limits demo on Windows).

    pip install "fakeredis[lua]"
    python scripts/dev/fake_redis.py [port]        # default 6379, Ctrl+C to stop

NOT for production: one process, nothing persisted. It speaks the Redis protocol well enough for the rate-limit counters
(`limits` uses Lua scripts, hence the [lua] extra) and for the revocation list.
"""
import sys

from fakeredis import TcpFakeServer

port = int(sys.argv[1]) if len(sys.argv) > 1 else 6379
server = TcpFakeServer(("127.0.0.1", port), server_type="redis")
print(f"fake redis listening on redis://127.0.0.1:{port}  (Ctrl+C to stop)", flush=True)
try:
    server.serve_forever()
except KeyboardInterrupt:
    pass
