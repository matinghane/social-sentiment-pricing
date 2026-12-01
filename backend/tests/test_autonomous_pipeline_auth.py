"""BUG-184: autonomous pipeline endpoints reject requests with no credentials.

One test per endpoint. The client sends no Authorization header and does not
set dependency_overrides, so removing Depends(get_current_user) fails these
tests.

The probe runs in a child process. test_autonomous_api.py pins DATABASE_URL
to sqlite at import, and other tests stub db.session; neither of those can
apply inside the child. Closing the unused async session needs greenlet,
which is not installed here, and that cleanup error would hide the 401.
The probe skips session.close after the auth check.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

_SENTINEL = "BUG184_STATUSES="
_BACKEND_DIR = Path(__file__).resolve().parents[1]
_ROUTE_PATH = _BACKEND_DIR / "api" / "v1" / "routes" / "autonomous_pipeline.py"

_TRIGGER = "POST /api/v1/autonomous/trigger"
_STREAM = "GET /api/v1/autonomous/stream/{product_id}"
_MONITOR_START = "POST /api/v1/autonomous/monitor/start"
_MONITOR_STOP = "POST /api/v1/autonomous/monitor/stop"
_HEALTH = "GET /api/v1/autonomous/health"


def _probe() -> None:
    """Request every autonomous route with no credentials and print statuses."""
    from cryptography.fernet import Fernet

    os.environ["DATABASE_URL"] = "postgresql://ssp_user:ssp_password@localhost:5432/ssp_db"
    os.environ["JWT_SECRET_KEY"] = "throwaway-jwt-secret-key-32chars!!"
    os.environ["ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    os.environ.setdefault("GEMINI_API_KEY", "test-key-not-real")

    sys.path.insert(0, str(_BACKEND_DIR))

    import importlib.util
    import inspect

    from sqlalchemy.ext.asyncio import AsyncSession

    async def _close_without_greenlet(self):
        return None

    AsyncSession.close = _close_without_greenlet

    spec = importlib.util.spec_from_file_location("autonomous_pipeline_bug184", _ROUTE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load {_ROUTE_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    from core.deps import get_current_user
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(module.router, prefix="/api/v1")
    if app.dependency_overrides:
        raise RuntimeError("auth probe must not override dependencies")

    endpoint_fns = {
        _TRIGGER: module.trigger_pipeline,
        _STREAM: module.stream_pipeline,
        _MONITOR_START: module.start_monitoring,
        _MONITOR_STOP: module.stop_monitoring,
        _HEALTH: module.autonomous_health,
    }
    depends_on_user = {}
    for key, fn in endpoint_fns.items():
        depends_on_user[key] = any(
            getattr(param.default, "dependency", None) is get_current_user
            for param in inspect.signature(fn).parameters.values()
        )

    with TestClient(app) as client:
        responses = {
            _TRIGGER: client.post("/api/v1/autonomous/trigger", json={}),
            _STREAM: client.get("/api/v1/autonomous/stream/demo-product"),
            _MONITOR_START: client.post("/api/v1/autonomous/monitor/start", json={}),
            _MONITOR_STOP: client.post("/api/v1/autonomous/monitor/stop"),
            _HEALTH: client.get("/api/v1/autonomous/health"),
        }

    payload = {}
    for key, response in responses.items():
        header_names = {name.lower() for name in response.request.headers}
        if "authorization" in header_names:
            raise RuntimeError("probe sent an Authorization header")
        payload[key] = {
            "status": response.status_code,
            "depends_on_user": depends_on_user[key],
        }

    print(_SENTINEL + json.dumps(payload), flush=True)


def _redact(text: str) -> str:
    text = re.sub(r"[A-Za-z][A-Za-z0-9+.-]*://\S+", "[url]", text)
    text = re.sub(r"(JWT_SECRET_KEY|ENCRYPTION_KEY)\S*", r"\1=[redacted]", text)
    return "\n".join(text.splitlines()[-40:])


@pytest.fixture(scope="module")
def unauthenticated_statuses() -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_BACKEND_DIR)
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve())],
        cwd=str(_BACKEND_DIR.parent),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr or completed.stdout or "probe exited non-zero"
        raise AssertionError(_redact(detail))
    line = next(
        (item for item in reversed(completed.stdout.splitlines()) if item.startswith(_SENTINEL)),
        None,
    )
    if line is None:
        detail = completed.stdout or completed.stderr or "probe printed no statuses"
        raise AssertionError(_redact(detail))
    return json.loads(line[len(_SENTINEL) :])


def _assert_rejected(statuses: dict, key: str) -> None:
    result = statuses[key]
    assert result["status"] in (401, 403), result["status"]
    assert result["depends_on_user"] is True


def test_autonomous_trigger_rejects_unauthenticated(unauthenticated_statuses):
    _assert_rejected(unauthenticated_statuses, _TRIGGER)


def test_autonomous_stream_rejects_unauthenticated(unauthenticated_statuses):
    _assert_rejected(unauthenticated_statuses, _STREAM)


def test_autonomous_monitor_start_rejects_unauthenticated(unauthenticated_statuses):
    _assert_rejected(unauthenticated_statuses, _MONITOR_START)


def test_autonomous_monitor_stop_rejects_unauthenticated(unauthenticated_statuses):
    _assert_rejected(unauthenticated_statuses, _MONITOR_STOP)


def test_autonomous_health_rejects_unauthenticated(unauthenticated_statuses):
    _assert_rejected(unauthenticated_statuses, _HEALTH)


if __name__ == "__main__":
    _probe()
