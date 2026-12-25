import os
import tempfile
from pathlib import Path

# Must be set before the app is imported, because settings load at import time.
_folder = tempfile.mkdtemp(prefix="contractpulse-")
os.environ["PULSE_DATABASE_URL"] = f"sqlite+aiosqlite:///{(Path(_folder) / 'test.db').as_posix()}"
os.environ["PULSE_SECRET_KEY"] = "test-only-key-that-is-long-enough-for-hs256"
os.environ["PULSE_SCHEDULER_ENABLED"] = "false"

import itertools  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

_numbers = itertools.count(1)


@pytest.fixture(scope="session")
def server():
    with TestClient(app) as client:
        yield client


@pytest.fixture
def client(server):
    """A client logged in as a brand new user."""
    server.cookies.clear()
    body = {"email": f"user{next(_numbers)}@example.com", "password": "correct horse"}
    assert server.post("/api/auth/register", json=body).status_code == 201
    yield server
    server.cookies.clear()
