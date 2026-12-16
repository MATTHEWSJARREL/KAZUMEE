"""
Fixtures for the launch-feature tests (YouTube connect, billing, live refresh,
per-streamer detection, quotas).

These run against a REAL Postgres (DATABASE_URL) because the app uses
Postgres-only SQL. Locally:

    DATABASE_URL=postgresql://... TOKEN_ENCRYPTION_KEY=<fernet key> \
    LEMONSQUEEZY_WEBHOOK_SECRET=whsec_test LEMONSQUEEZY_VARIANT_CREATOR=111 \
    LEMONSQUEEZY_VARIANT_PRO=222 PLAN_FREE_MONTHLY_CLIPS=2 \
    python -m pytest tests/launch
"""

import os
import uuid

import pytest

# These tests create throwaway users/clips. Never point them at production.
if (os.getenv("APP_ENV") or "").lower() in ("prod", "production") or os.getenv("FLY_APP_NAME"):
    raise RuntimeError("Refusing to run launch tests against a production environment/database")

os.environ.setdefault("LEMONSQUEEZY_WEBHOOK_SECRET", "whsec_test")
os.environ.setdefault("LEMONSQUEEZY_VARIANT_CREATOR", "111")
os.environ.setdefault("LEMONSQUEEZY_VARIANT_PRO", "222")
os.environ.setdefault("LEMONSQUEEZY_API_KEY", "test")
os.environ.setdefault("LEMONSQUEEZY_STORE_ID", "1")
os.environ.setdefault("PLAN_FREE_MONTHLY_CLIPS", "2")
os.environ.setdefault("YOUTUBE_CLIENT_ID", "test-client")
os.environ.setdefault("YOUTUBE_CLIENT_SECRET", "test-secret")
os.environ.setdefault("YOUTUBE_REDIRECT_URI", "http://testserver/api/platforms/youtube/callback")
os.environ.setdefault("FRONTEND_URL", "http://frontend.test")

from fastapi.testclient import TestClient  # noqa: E402

from backend.main import app, _ensure_runtime_schema_compatibility  # noqa: E402
from backend.database.session import Base, engine  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _schema():
    Base.metadata.create_all(bind=engine)
    _ensure_runtime_schema_compatibility()
    yield


@pytest.fixture(scope="session")
def client():
    # No `with` → lifespan (background pollers) does not start during tests.
    return TestClient(app)


def _register(client):
    """Create a streamer account directly (the /auth/register route is rate-limited to 10/min)."""
    from backend.core.auth import create_user, create_session
    from backend.database.models.streamer import Streamer
    from backend.database.session import SessionLocal

    email = f"launch-{uuid.uuid4().hex[:10]}@test.kazumee"
    user = create_user(email, "Sup3r-secret-pass!", role="streamer")
    db = SessionLocal()
    try:
        s = Streamer(user_id=user.id, username=email, display_name=email, platform="local")
        db.add(s)
        db.commit()
        db.refresh(s)
        sid = s.id
    finally:
        db.close()
    token = create_session(user.id)
    return {"token": token, "streamer_id": int(sid), "email": email,
            "headers": {"Authorization": f"Bearer {token}"}}


@pytest.fixture
def streamer(client):
    return _register(client)


@pytest.fixture
def other_streamer(client):
    return _register(client)
