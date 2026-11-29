"""用户长期记忆 Repository 的离线测试。"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from trippilot.db import memory_repo
from trippilot.memory.contracts import MemoryItem, MemoryOperation


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.statements = []

    async def execute(self, statement):
        self.statements.append(statement)
        return _FakeResult(self.rows)


@pytest.mark.asyncio
async def test_list_active_user_memories_scopes_user_and_maps_rows(monkeypatch):
    session = _FakeSession(
        [
            SimpleNamespace(memory_key="diet.restriction", memory_value=["不吃辣"]),
            SimpleNamespace(memory_key="hotel.location", memory_value="靠近地铁站"),
        ]
    )

    @asynccontextmanager
    async def fake_scope():
        yield session

    monkeypatch.setattr(memory_repo, "session_scope", fake_scope)

    items = await memory_repo.list_active_user_memories(user_id=7)

    assert items == [
        MemoryItem(key="diet.restriction", value=["不吃辣"]),
        MemoryItem(key="hotel.location", value="靠近地铁站"),
    ]
    sql = str(session.statements[0])
    assert "user_memories.user_id" in sql
    assert "user_memories.status" in sql


@pytest.mark.asyncio
async def test_apply_memory_operations_upserts_current_value_and_increments_version(monkeypatch):
    session = _FakeSession()

    @asynccontextmanager
    async def fake_scope():
        yield session

    monkeypatch.setattr(memory_repo, "session_scope", fake_scope)
    operation = MemoryOperation(
        action="upsert",
        key="diet.restriction",
        value=["不吃辣"],
        evidence="我不吃辣",
    )

    await memory_repo.apply_memory_operations(
        user_id=7,
        operations=[operation],
        turn_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
    )

    compiled = session.statements[0].compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "ON CONFLICT (user_id, memory_key) DO UPDATE" in sql
    assert "user_memories.version +" in sql
    assert "IS DISTINCT FROM" in sql
    assert "active" in compiled.params.values()
    assert ["不吃辣"] in compiled.params.values()


@pytest.mark.asyncio
async def test_apply_memory_operations_marks_explicit_delete_and_increments_version(monkeypatch):
    session = _FakeSession()

    @asynccontextmanager
    async def fake_scope():
        yield session

    monkeypatch.setattr(memory_repo, "session_scope", fake_scope)
    operation = MemoryOperation(
        action="delete",
        key="hotel.location",
        value=None,
        evidence="忘掉我喜欢住地铁站这件事",
    )

    await memory_repo.apply_memory_operations(
        user_id=7,
        operations=[operation],
        turn_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
    )

    compiled = session.statements[0].compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert sql.startswith("UPDATE user_memories")
    assert "user_memories.version +" in sql
    assert "deleted" in compiled.params.values()
    assert "user_memories.status" in sql
