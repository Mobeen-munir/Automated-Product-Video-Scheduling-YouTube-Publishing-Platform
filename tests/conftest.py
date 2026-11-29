"""Pytest fixtures providing isolated per-test SQLite DB and local storage."""

import io
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


@pytest.fixture()
def app_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "test.db"
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("APP_SECRET_KEY", "test-secret-key-at-least-32-bytes-long")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path.as_posix()}")
    monkeypatch.setenv("STORAGE_MODE", "local")
    monkeypatch.setenv("LOCAL_STORAGE_DIR", str(storage_dir))
    monkeypatch.setenv("EMBEDDED_WORKER", "false")
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "")

    from app.config import get_settings
    import app.database as db_mod
    from app.rate_limit import rate_limiter

    get_settings.cache_clear()
    rate_limiter.reset()

    new_engine = db_mod.create_app_engine(f"sqlite:///{db_path.as_posix()}")
    db_mod.engine = new_engine
    db_mod.SessionLocal.configure(bind=new_engine)
    db_mod.Base.metadata.create_all(bind=new_engine)

    yield {
        "db_path": db_path,
        "storage_dir": storage_dir,
        "engine": new_engine,
        "SessionLocal": db_mod.SessionLocal,
    }

    new_engine.dispose()
    get_settings.cache_clear()


@pytest.fixture()
def client(app_env):
    from app.main import create_app

    app = create_app()
    with TestClient(app) as tc:
        yield tc


def make_test_png_bytes() -> bytes:
    img = Image.new("RGB", (64, 64), color=(20, 90, 200))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_test_mp4_bytes(extra_size: int = 64) -> bytes:
    ftyp = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41"
    mdat = b"\x00\x00\x00\x18mdat" + (b"\x01" * extra_size)
    return ftyp + mdat


def register_and_login(tc: TestClient, email: str, password: str = "StrongPass123!", full_name: str = "Test User") -> dict[str, str]:
    resp = tc.post(
        "/api/auth/register",
        json={"email": email, "full_name": full_name, "password": password},
    )
    assert resp.status_code == 201, resp.text
    csrf = resp.json()["csrf_token"]
    return {"X-CSRF-Token": csrf}
