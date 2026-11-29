"""用户长期记忆提取服务的离线测试。"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from trippilot.memory import service as memory_service
from trippilot.memory.contracts import MemoryItem, MemoryOperation


class _CapturingExtractor:
    def __init__(self, content: str):
        self.content = content
        self.calls: list[tuple[Any, Any]] = []

    async def ainvoke(self, messages: Any, config: Any = None):
        self.calls.append((messages, config))
        return AIMessage(content=self.content)


@pytest.mark.asyncio
async def test_extract_and_apply_memories_uses_dialogue_text_and_applies_valid_operations(
    monkeypatch,
):
    extractor = _CapturingExtractor(
        json.dumps(
            {
                "operations": [
                    {
                        "action": "upsert",
                        "key": "diet.restriction",
                        "value": ["不吃辣"],
                        "evidence": "我不吃辣",
                        "confidence": "high",
                    }
                ]
            },
            ensure_ascii=False,
        )
    )
    applied: list[dict[str, Any]] = []

    async def fake_apply(**kwargs):
        applied.append(kwargs)

    monkeypatch.setattr(memory_service.memory_repo, "apply_memory_operations", fake_apply)
    turn_id = uuid.uuid4()
    conversation_id = uuid.uuid4()

    count = await memory_service.extract_and_apply_memories(
        user_id=7,
        user_text="我不吃辣，帮我规划南京行程",
        assistant_text="已记录，后续会避开辣味餐厅。",
        turn_id=turn_id,
        conversation_id=conversation_id,
        extractor_llm=extractor,
    )

    assert count == 1
    assert applied == [
        {
            "user_id": 7,
            "operations": [
                MemoryOperation(
                    action="upsert",
                    key="diet.restriction",
                    value=["不吃辣"],
                    evidence="我不吃辣",
                )
            ],
            "turn_id": turn_id,
            "conversation_id": conversation_id,
        }
    ]
    messages, config = extractor.calls[0]
    assert "diet.restriction" in messages[0].content
    assert "我不吃辣，帮我规划南京行程" in messages[-1].content
    assert "已记录，后续会避开辣味餐厅。" in messages[-1].content
    assert config == {"tags": ["internal_llm"]}


@pytest.mark.asyncio
async def test_extract_and_apply_memories_isolates_extractor_failure(monkeypatch):
    class BrokenExtractor:
        async def ainvoke(self, messages: Any, config: Any = None):
            raise RuntimeError("LLM timeout")

    async def forbidden_apply(**kwargs):
        raise AssertionError("提取失败时不应写库")

    monkeypatch.setattr(memory_service.memory_repo, "apply_memory_operations", forbidden_apply)

    count = await memory_service.extract_and_apply_memories(
        user_id=7,
        user_text="我不吃辣",
        assistant_text="好的",
        turn_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        extractor_llm=BrokenExtractor(),
    )

    assert count == 0


@pytest.mark.asyncio
async def test_load_user_memory_block_formats_active_memories(monkeypatch):
    async def fake_list(*, user_id):
        assert user_id == 7
        return [
            MemoryItem(key="diet.restriction", value=["不吃辣"]),
            MemoryItem(key="hotel.location", value="靠近地铁站"),
        ]

    monkeypatch.setattr(memory_service.memory_repo, "list_active_user_memories", fake_list)

    block = await memory_service.load_user_memory_block(user_id=7)

    assert "<user_memory>" in block
    assert "不吃辣" in block
    assert "靠近地铁站" in block


@pytest.mark.asyncio
async def test_load_user_memory_block_isolates_recall_failure(monkeypatch):
    async def broken_list(*, user_id):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(memory_service.memory_repo, "list_active_user_memories", broken_list)

    assert await memory_service.load_user_memory_block(user_id=7) == ""


@pytest.mark.asyncio
async def test_extract_and_apply_memories_serializes_same_user(monkeypatch):
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    class BlockingExtractor:
        def __init__(self):
            self.calls = 0

        async def ainvoke(self, messages: Any, config: Any = None):
            self.calls += 1
            if self.calls == 1:
                first_started.set()
                await release_first.wait()
            return AIMessage(
                content=json.dumps(
                    {
                        "operations": [
                            {
                                "action": "upsert",
                                "key": "diet.restriction",
                                "value": ["不吃辣"],
                                "evidence": "我不吃辣",
                                "confidence": "high",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )
            )

    async def fake_apply(**kwargs):
        return None

    monkeypatch.setattr(memory_service.memory_repo, "apply_memory_operations", fake_apply)
    extractor = BlockingExtractor()
    first = asyncio.create_task(
        memory_service.extract_and_apply_memories(
            user_id=7,
            user_text="我不吃辣",
            assistant_text="好的",
            turn_id=uuid.uuid4(),
            conversation_id=uuid.uuid4(),
            extractor_llm=extractor,
        )
    )
    await asyncio.wait_for(first_started.wait(), timeout=1)
    second = asyncio.create_task(
        memory_service.extract_and_apply_memories(
            user_id=7,
            user_text="我不吃辣",
            assistant_text="好的",
            turn_id=uuid.uuid4(),
            conversation_id=uuid.uuid4(),
            extractor_llm=extractor,
        )
    )
    await asyncio.sleep(0)
    assert extractor.calls == 1

    release_first.set()
    await asyncio.gather(first, second)
    assert extractor.calls == 2


@pytest.mark.asyncio
async def test_shutdown_memory_tasks_cancels_and_waits():
    started = asyncio.Event()
    stopped = asyncio.Event()

    class BlockingExtractor:
        async def ainvoke(self, messages: Any, config: Any = None):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

    task = memory_service.schedule_memory_extraction(
        user_id=7,
        user_text="我不吃辣",
        assistant_text="好的",
        turn_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        extractor_llm=BlockingExtractor(),
    )
    await asyncio.wait_for(started.wait(), timeout=1)

    await memory_service.shutdown_memory_tasks()

    assert task is not None
    assert task.cancelled()
    assert stopped.is_set()


def test_schedule_memory_extraction_skips_chitchat_and_missing_extractor():
    assert (
        memory_service.schedule_memory_extraction(
            user_id=7,
            user_text="你好",
            assistant_text="你好，我是 TripPilot。",
            turn_id=uuid.uuid4(),
            conversation_id=uuid.uuid4(),
            extractor_llm=_CapturingExtractor("{}"),
        )
        is None
    )
    assert (
        memory_service.schedule_memory_extraction(
            user_id=7,
            user_text="我不吃辣",
            assistant_text="好的",
            turn_id=uuid.uuid4(),
            conversation_id=uuid.uuid4(),
            extractor_llm=None,
        )
        is None
    )
