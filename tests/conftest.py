"""pytest 公共夹具：每个测试使用独立临时 SQLite 库。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def db_path(tmp_path, monkeypatch) -> str:
    path = tmp_path / "test_coating.db"
    monkeypatch.setenv("DB_PATH", str(path))
    return str(path)


@pytest.fixture
def client(db_path):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as test_client:
        yield test_client
