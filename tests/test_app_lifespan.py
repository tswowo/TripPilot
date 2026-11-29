"""FastAPI 生命周期内嵌向量化 Worker 的隔离测试。"""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from trippilot.api import main as app_main


class FakeSaver:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def setup(self):
        return None


@pytest.mark.asyncio
async def test_lifespan_starts_and_stops_vectorization_worker(monkeypatch):
    started = asyncio.Event()
    stopped = asyncio.Event()
    graph = object()
    disposed = []

    async def load_tools(settings):
        return []

    async def run_worker(*, install_signal_handlers):
        assert install_signal_handlers is False
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def dispose_engine():
        disposed.append(True)

    monkeypatch.setattr(
        app_main,
        "get_settings",
        lambda: SimpleNamespace(secret_key="test-secret", postgres_uri="postgresql://test"),
    )
    monkeypatch.setattr(app_main, "load_runtime_tools", load_tools)
    monkeypatch.setattr(
        app_main.AsyncPostgresSaver,
        "from_conn_string",
        staticmethod(lambda uri: FakeSaver()),
    )
    monkeypatch.setattr(app_main, "build_graph", lambda saver, tools: graph)
    monkeypatch.setattr(app_main, "run_worker", run_worker)
    monkeypatch.setattr(app_main, "dispose_engine", dispose_engine)

    app = FastAPI()
    async with app_main.lifespan(app):
        await asyncio.wait_for(started.wait(), timeout=1)
        assert app.state.graph is graph

    assert stopped.is_set()
    assert disposed == [True]
