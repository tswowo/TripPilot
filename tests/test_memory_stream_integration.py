"""长期记忆随本轮图执行配置传递的测试。"""

from __future__ import annotations

import pytest

from trippilot.graph.stream import stream_graph_events


@pytest.mark.asyncio
async def test_stream_graph_events_passes_memory_block_in_run_config():
    captured = {}

    class FakeGraph:
        async def astream(self, inputs, config, stream_mode):
            captured["inputs"] = inputs
            captured["config"] = config
            captured["stream_mode"] = stream_mode
            if False:
                yield None

    events = [
        event
        async for event in stream_graph_events(
            FakeGraph(),
            thread_id="thread-1",
            user_message="帮我规划行程",
            memory_block="<user_memory>不吃辣</user_memory>",
        )
    ]

    assert events == []
    assert captured["config"]["configurable"]["__memory_block"] == "<user_memory>不吃辣</user_memory>"
    assert captured["inputs"]["messages"][0].content == "帮我规划行程"
