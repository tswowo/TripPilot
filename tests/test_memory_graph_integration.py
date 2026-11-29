"""长期记忆注入 LangGraph 模型输入的集成测试。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.checkpoint.memory import InMemorySaver

from trippilot.graph import builder as graph_builder


class _CapturingModel:
    def __init__(self):
        self.messages = []

    async def ainvoke(self, messages):
        self.messages = list(messages)
        return AIMessage(content="好的")


@pytest.mark.asyncio
async def test_call_model_injects_memory_without_changing_state_or_system_prompt(monkeypatch):
    model = _CapturingModel()
    monkeypatch.setattr(graph_builder, "get_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(graph_builder, "build_model_pair", lambda settings, tools: (model, model))
    monkeypatch.setattr(graph_builder, "build_chat_only_model", lambda settings=None: model)
    monkeypatch.setattr(graph_builder, "build_summarizer_model", lambda settings=None: model)
    graph = graph_builder.build_graph(tools=[])
    original = HumanMessage(content="帮我规划南京行程")
    memory_block = "<user_memory>\n- 饮食限制：不吃辣\n</user_memory>"

    await graph.ainvoke(
        {"messages": [original]},
        config={"configurable": {"__memory_block": memory_block}},
    )

    assert len(model.messages) == 2
    assert isinstance(model.messages[0], SystemMessage)
    assert model.messages[0].content == graph_builder.SYSTEM_PROMPT
    assert isinstance(model.messages[1], HumanMessage)
    assert memory_block in model.messages[1].content
    assert original.content == "帮我规划南京行程"


@pytest.mark.asyncio
async def test_call_model_does_not_inject_memory_into_chitchat(monkeypatch):
    model = _CapturingModel()
    monkeypatch.setattr(graph_builder, "get_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(graph_builder, "build_model_pair", lambda settings, tools: (model, model))
    monkeypatch.setattr(graph_builder, "build_chat_only_model", lambda settings=None: model)
    monkeypatch.setattr(graph_builder, "build_summarizer_model", lambda settings=None: model)
    graph = graph_builder.build_graph(tools=[])

    await graph.ainvoke(
        {"messages": [HumanMessage(content="你好")]},
        config={"configurable": {"__memory_block": "<user_memory>不吃辣</user_memory>"}},
    )

    assert len(model.messages) == 2
    assert model.messages[0].content == graph_builder.CHITCHAT_SYSTEM_PROMPT
    assert model.messages[1].content == "你好"


@pytest.mark.asyncio
async def test_memory_block_is_not_persisted_in_checkpoint(monkeypatch):
    model = _CapturingModel()
    monkeypatch.setattr(graph_builder, "get_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(graph_builder, "build_model_pair", lambda settings, tools: (model, model))
    monkeypatch.setattr(graph_builder, "build_chat_only_model", lambda settings=None: model)
    monkeypatch.setattr(graph_builder, "build_summarizer_model", lambda settings=None: model)
    graph = graph_builder.build_graph(checkpointer=InMemorySaver(), tools=[])
    config = {
        "configurable": {
            "thread_id": "memory-checkpoint-test",
            "__memory_block": "<user_memory>SECRET_MEMORY</user_memory>",
        }
    }

    await graph.ainvoke({"messages": [HumanMessage(content="帮我规划行程")]}, config=config)
    snapshot = await graph.aget_state(config)

    assert "SECRET_MEMORY" not in repr(snapshot.metadata)
    assert "SECRET_MEMORY" not in repr(snapshot.config)
    assert "SECRET_MEMORY" in model.messages[1].content
