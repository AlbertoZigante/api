import os

import pytest
from fastapi.testclient import TestClient

from app.config import Settings

# The tests never read a developer's .env (it holds local sign-in, plans, limits...): they run on defaults plus the
# variables set below.
Settings.model_config["env_file"] = None
# ... nor the variables of the SHELL. `$env:USER_AUTH_REQUIRED = "true"` in PowerShell (or a leftover from a demo script)
# lasts for the whole session and, being an environment variable, beats every default: the suite then fails by the
# hundred (401s everywhere). Remove every variable that is a setting of the app before anything is imported; the few the
# tests need are set below.
for _name in list(os.environ):
    if _name.lower() in Settings.model_fields:
        del os.environ[_name]

# Tests must NOT depend on a developer's local .env: an API_KEYS there would turn auth on and every
# request would answer 401. Env vars beat .env in pydantic-settings, so force auth OFF before the app
# is imported; the tests that exercise auth enable it explicitly (dependency_overrides).
os.environ["API_KEYS"] = ""
os.environ["JWT_SECRET"] = ""
os.environ["JWT_PUBLIC_KEY"] = ""
os.environ["ENV"] = "development"
# a few hundred requests per test run from one client: the real limits are exercised by tests/test_rate_limit.py
os.environ["NESTING_EXECUTOR"] = "thread"  # worker processes are covered by tests/test_nesting_runner.py
os.environ["RATE_LIMIT"] = "100000/minute"
os.environ["RATE_LIMIT_HEAVY"] = "100000/minute"
os.environ["AUTH_FAIL_LIMIT"] = "100000/minute"
# identical nesting requests would be answered from the result cache and an exhausted slot would be waited for: the
# tests of the limits want neither (tests/test_dos_hardening.py switches them on where they are the subject)
os.environ["NESTING_CACHE_ENTRIES"] = "0"
os.environ["NESTING_QUEUE_WAIT_S"] = "0"
os.environ["NESTING_PER_USER"] = "0"
os.environ["NESTING_PER_IP"] = "0"

from app.catalog.loader import load_materials  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(scope="session")
def catalog():
    return load_materials()


@pytest.fixture()
def client(monkeypatch):
    from app.config import get_settings
    from app.ratelimit import reset_limits

    monkeypatch.setenv("API_KEYS", "")
    get_settings.cache_clear()
    reset_limits()
    with TestClient(app) as c:
        yield c


def panel(id, w, h, material="Melamine White 18mm", thickness=18, **kw):
    return {"id": id, "name": id, "pieceCode": f"P-{id}", "width": w, "height": h,
            "thickness": thickness, "material": material, **kw}


# ----------------------------------------------------------------------- per-stage golden report
_stage_counts: dict[str, dict[str, int]] = {}


def pytest_runtest_logreport(report):
    """Collects pass / fail counts per golden stage (test ids look like `bom-box_plain`)."""
    if "test_stage_matches_golden[" not in report.nodeid:
        return
    if report.when == "call" or (report.when == "setup" and report.skipped):
        stage = report.nodeid.split("[", 1)[1].split("-", 1)[0]
        outcome = {"passed": "passed", "failed": "FAILED", "skipped": "skipped"}[report.outcome]
        _stage_counts.setdefault(stage, {}).setdefault(outcome, 0)
        _stage_counts[stage][outcome] += 1


def pytest_terminal_summary(terminalreporter):
    if not _stage_counts:
        return
    terminalreporter.section("golden stages (frozen reference vs API)")
    for stage, counts in _stage_counts.items():
        terminalreporter.write_line(f"{stage:<14} " + "  ".join(f"{k}: {v}" for k, v in counts.items()))
