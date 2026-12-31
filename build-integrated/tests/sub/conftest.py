import socket
import tempfile
from pathlib import Path

import pytest

from subfeed.store import store
from subfeed.worker import subscribe


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("fixture attempted network access")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)


@pytest.fixture
def scope():
    return {"owner": "synthetic", "instance": "unit", "generation": "g1", "private": True}


@pytest.fixture
def db(scope):
    with store(scope) as conn:
        yield conn


@pytest.fixture
def folder():
    with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1], prefix=".tmp") as root:
        yield Path(root)


@pytest.fixture
def rss(db):
    return subscribe(db, "rss", "https://test.example/rss", authorized=True, now=0)
