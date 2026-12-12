import httpx
import pytest
from ai_fixtures import CATALOG, ScriptedProvider
from fastapi.testclient import TestClient

from jma.app import create_app
from jma.config import Settings
from jma.services import Deps


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path / "data", worker_poll_seconds=0.05)


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as c:
        yield c


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    prov = ScriptedProvider()
    http = lambda: httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=CATALOG)))
    s = Settings(data_dir=tmp_path / "d", worker_enabled=False)
    deps = Deps(http=http, extra={"ai_provider": prov})
    with TestClient(create_app(s, deps), base_url="http://127.0.0.1:8765") as c:
        tok = c.get("/api/v1/session").json()["token"]
        c.headers.update({"origin": "http://127.0.0.1:8765", "x-jma-token": tok})
        yield c, s, prov


