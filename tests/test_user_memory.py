"""用户长期记忆的离线契约测试。"""

from __future__ import annotations

from langchain_core.messages import HumanMessage, SystemMessage

from trippilot.memory.contracts import (
    MEMORY_KEY_SPECS,
    MemoryItem,
    MemoryOperation,
    format_memory_block,
    inject_memory_into_messages,
    parse_memory_operations,
)


def test_inject_memory_only_changes_latest_human_message_copy():
    system = SystemMessage(content="STATIC_SYSTEM_PROMPT")
    old_human = HumanMessage(content="历史问题")
    latest_human = HumanMessage(content="帮我规划南京行程")
    messages = [system, old_human, latest_human]

    injected = inject_memory_into_messages(
        messages,
        "<user_memory>\n- 饮食限制：不吃辣\n</user_memory>",
    )

    assert injected[0] is system
    assert injected[1] is old_human
    assert injected[2] is not latest_human
    assert "帮我规划南京行程" in injected[2].content
    assert "<user_memory>" in injected[2].content
    assert "不吃辣" in injected[2].content
    assert latest_human.content == "帮我规划南京行程"
    assert sum(isinstance(message, SystemMessage) for message in injected) == 1


def test_parse_memory_operations_accepts_registered_key_and_exact_evidence():
    raw = """
    {
      "operations": [
        {
          "action": "upsert",
          "key": "diet.restriction",
          "value": ["不吃辣"],
          "evidence": "我不吃辣",
          "confidence": "high"
        }
      ]
    }
    """

    operations = parse_memory_operations(raw, user_text="我不吃辣，帮我规划南京行程")

    assert operations == [
        MemoryOperation(
            action="upsert",
            key="diet.restriction",
            value=["不吃辣"],
            evidence="我不吃辣",
        )
    ]


def test_parse_memory_operations_rejects_unknown_keys_and_fabricated_evidence():
    raw = """
    {
      "operations": [
        {
          "action": "upsert",
          "key": "diet.favorite_color",
          "value": "蓝色",
          "evidence": "我不吃辣",
          "confidence": "high"
        },
        {
          "action": "upsert",
          "key": "hotel.location",
          "value": "靠近地铁站",
          "evidence": "用户喜欢住在地铁站附近",
          "confidence": "high"
        }
      ]
    }
    """

    assert parse_memory_operations(raw, user_text="我不吃辣") == []


def test_parse_memory_operations_rejects_non_string_key_and_action_without_raising():
    raw = """
    {
      "operations": [
        {"action": {}, "key": ["diet.restriction"], "evidence": "我不吃辣", "confidence": "high"},
        {"action": "upsert", "key": ["diet.restriction"], "value": "不吃辣", "evidence": "我不吃辣", "confidence": "high"}
      ]
    }
    """

    assert parse_memory_operations(raw, user_text="我不吃辣") == []


def test_format_memory_block_uses_registry_order_and_human_labels():
    items = [
        MemoryItem(key="hotel.location", value="靠近地铁站"),
        MemoryItem(key="diet.restriction", value=["不吃辣", "海鲜过敏"]),
    ]

    block = format_memory_block(items)

    assert block.startswith("<user_memory>")
    assert block.endswith("</user_memory>")
    assert block.index("饮食限制") < block.index("住宿位置偏好")
    assert "- 饮食限制：不吃辣、海鲜过敏" in block
    assert "- 住宿位置偏好：靠近地铁站" in block
    assert set(MEMORY_KEY_SPECS) >= {item.key for item in items}
