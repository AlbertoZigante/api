FROM python:3.12-slim
WORKDIR /srv
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY pyproject.toml .
RUN pip install --no-cache-dir ".[redis]"
COPY app ./app
RUN useradd -m appuser
USER appuser
ENV PORT=8000 ENV=production
# Client IP (rate limits, login throttle, logs): uvicorn's proxy-header handling is OFF on purpose. With
# FORWARDED_ALLOW_IPS=* it takes the LEFT-most X-Forwarded-For entry, which the client writes itself (measured: a made-up
# header defeats every per-IP limit). The app reads the header itself (app/clientip.py) and trusts only the last
# TRUSTED_PROXY_HOPS entries, i.e. the ones appended by the proxies in front of it. Set it for your platform:
#   0 = nothing in front (default)   1 = Cloud Run / Render / Fly / Railway / one load balancer   2 = Cloudflare + platform
ENV TRUSTED_PROXY_HOPS=0
EXPOSE 8000
# ENV=production refuses to start without API_KEYS and / or JWT_SECRET (see docs/SECURITY.md); one process: the nesting
# worker processes are the parallelism, and the rate-limit counters live in this process unless RATE_LIMIT_STORAGE=redis://... (needed with more than one
# instance).
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --no-proxy-headers"]
