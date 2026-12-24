from contextlib import contextmanager

import app.api as api
from fastapi.testclient import TestClient


def test_health_ok(monkeypatch):
    class FakeConn:
        def execute(self, *_):
            class R:
                def fetchone(self):
                    return {"n": 1}

            return R()

    @contextmanager
    def fake_connect():
        yield FakeConn()

    monkeypatch.setattr(api, "connect", fake_connect)
    r = TestClient(api.app).get("/health")
    assert r.status_code == 200
    assert r.json()["db"] == {"ok": True, "migrations": 1}


def test_health_reports_db_down(monkeypatch):
    @contextmanager
    def broken_connect():
        raise ConnectionError("no db")
        yield

    monkeypatch.setattr(api, "connect", broken_connect)
    r = TestClient(api.app).get("/health")
    assert r.status_code == 503
    assert r.json()["status"] == "degraded"
