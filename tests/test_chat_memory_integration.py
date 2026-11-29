"""聊天结束后调度长期记忆提取的集成测试。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessageChunk

from trippilot.api import chat as chat_api


class _FakeRawRequest:
    def __init__(self):
        self.app = SimpleNamespace(state=SimpleNamespace(memory_extractor=object()))

    async def is_disconnected(self):
        return False


@pytest.mark.asyncio
async def test_chat_schedules_memory_extraction_after_completed_turn(monkeypatch):
    scheduled: list[dict] = []
    finalized: list[dict] = []
    stream_calls: list[dict] = []

    async def fake_init_turn(**kwargs):
        return True

    async def fake_finalize_turn(**kwargs):
        finalized.append(kwargs)

    async def fake_stream_graph_events(*args, **kwargs):
        stream_calls.append(kwargs)
        yield "delta", {"content": "已记录，后续会避开辣味餐厅。"}
        yield "messages", (AIMessageChunk(content=""), {})

    async def fake_load_memory_block(*, user_id):
        assert user_id == 7
        return "<user_memory>不吃辣</user_memory>"

    def fake_schedule(**kwargs):
        scheduled.append(kwargs)

    monkeypatch.setattr(chat_api, "init_turn", fake_init_turn)
    monkeypatch.setattr(chat_api, "finalize_turn", fake_finalize_turn)
    monkeypatch.setattr(chat_api, "stream_graph_events", fake_stream_graph_events)
    monkeypatch.setattr(chat_api, "load_user_memory_block", fake_load_memory_block)
    monkeypatch.setattr(chat_api, "schedule_memory_extraction", fake_schedule)
    raw_request = _FakeRawRequest()
    conversation_id = uuid.uuid4()

    response = await chat_api.chat(
        chat_api.ChatRequest(message="我不吃辣", conversation_id=conversation_id),
        raw_request,
        {"uid": 7},
        object(),
    )
    chunks = [chunk async for chunk in response.body_iterator]

    assert any("event: done" in chunk for chunk in chunks)
    assert finalized[0]["msg_status"] == "completed"
    assert finalized[0]["content"] == "已记录，后续会避开辣味餐厅。"
    assert stream_calls[0]["memory_block"] == "<user_memory>不吃辣</user_memory>"
    assert len(scheduled) == 1
    assert scheduled[0]["user_id"] == 7
    assert scheduled[0]["user_text"] == "我不吃辣"
    assert scheduled[0]["assistant_text"] == "已记录，后续会避开辣味餐厅。"
    assert isinstance(scheduled[0]["turn_id"], uuid.UUID)
    assert scheduled[0]["conversation_id"] == conversation_id
    assert scheduled[0]["extractor_llm"] is raw_request.app.state.memory_extractor
