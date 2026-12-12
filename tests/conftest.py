import pytest
from fastapi.testclient import TestClient

from jma.app import create_app
from jma.config import Settings


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path / "data", worker_poll_seconds=0.05)


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as c:
        yield c
