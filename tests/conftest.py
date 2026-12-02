"""Shared pytest fixtures.

The repair tests point ``DATABASE_URL`` at a per-test SQLite file *before*
the TestClient lifespan starts, so the app's own lifespan builds the
engine (with WAL/busy-timeout pragmas) and every request is isolated.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "repair_test.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    with TestClient(app) as c:
        yield c
