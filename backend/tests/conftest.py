import importlib
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MOSCAN_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MOSCAN_FRONTEND_DIR", str(ROOT / "frontend"))
    monkeypatch.setenv("MOSCAN_SIMULATE_HW", "1")
    monkeypatch.setenv("MOSCAN_ALLOW_LAN_SETUP", "1")

    import backend.main as main_mod
    importlib.reload(main_mod)
    return main_mod, data_dir


@pytest.fixture()
def client(app_env):
    main_mod, _ = app_env
    with TestClient(main_mod.app) as c:
        yield c, main_mod


@pytest.fixture()
def authed_client(client):
    c, main_mod = client
    r = c.post("/api/v1/setup", json={"username": "admin", "password": "secret123"})
    assert r.status_code == 200 and r.json()["ok"] is True
    r2 = c.post("/api/v1/auth/login", json={"username": "admin", "password": "secret123", "remember": True})
    assert r2.status_code == 200 and r2.json()["ok"] is True
    return c, main_mod
