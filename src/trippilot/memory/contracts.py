"""用户长期记忆的词表、校验与瞬时注入契约。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.messages import BaseMessage, HumanMessage


@dataclass(frozen=True)
class MemoryKeySpec:
    label: str
    description: str
    value_type: Literal["string", "string_list"]
    aliases: tuple[str, ...]


MEMORY_KEY_SPECS: dict[str, MemoryKeySpec] = {
    "diet.restriction": MemoryKeySpec(
        label="饮食限制",
        description="用户明确表达的忌口、过敏或不能吃的食物",
        value_type="string_list",
        aliases=("忌口", "过敏", "不能吃", "不吃"),
    ),
    "hotel.location": MemoryKeySpec(
        label="住宿位置偏好",
        description="用户对酒店地理位置的长期偏好",
        value_type="string",
        aliases=("住哪里", "住宿位置", "靠近地铁", "商圈"),
    ),
    "hotel.budget": MemoryKeySpec(
        label="住宿预算偏好",
        description="用户单晚住宿预算的长期偏好",
        value_type="string",
        aliases=("酒店预算", "住宿预算", "每晚"),
    ),
    "travel.pace": MemoryKeySpec(
        label="出行节奏",
        description="用户对行程松紧、每日景点数量的长期偏好",
        value_type="string",
        aliases=("节奏", "每天几个", "特种兵", "慢游"),
    ),
    "transport.avoid_red_eye": MemoryKeySpec(
        label="交通避坑",
        description="用户明确避开的交通方式或时段",
        value_type="string",
        aliases=("红眼", "不坐", "交通避坑"),
    ),
    "budget.level": MemoryKeySpec(
        label="整体预算档位",
        description="用户对整体旅行预算档位的长期偏好",
        value_type="string",
        aliases=("预算档位", "经济型", "穷游", "高端"),
    ),
}


@dataclass(frozen=True)
class MemoryOperation:
    action: Literal["upsert", "delete"]
    key: str
    value: str | list[str] | None
    evidence: str


@dataclass(frozen=True)
class MemoryItem:
    key: str
    value: str | list[str]


def format_memory_block(
    memories: Sequence[MemoryItem],
    *,
    max_chars: int = 800,
) -> str:
    """按固定词表顺序格式化记忆，并限制注入模型的字符预算。"""
    values = {item.key: item.value for item in memories if item.key in MEMORY_KEY_SPECS}
    lines: list[str] = []
    for key, spec in MEMORY_KEY_SPECS.items():
        value = values.get(key)
        if value is None:
            continue
        rendered = "、".join(value) if isinstance(value, list) else value
        lines.append(f"- {spec.label}：{rendered}")

    header = "<user_memory>\n以下为用户已明确确认的长期偏好："
    footer = "</user_memory>"
    selected: list[str] = []
    used = len(header) + len(footer)
    for line in lines:
        if used + len(line) + 1 > max_chars:
            break
        selected.append(line)
        used += len(line) + 1
    if not selected:
        return ""
    return f"{header}\n" + "\n".join(selected) + f"\n{footer}"


def _normalize_value(key: str, value: Any) -> str | list[str] | None:
    spec = MEMORY_KEY_SPECS[key]
    if spec.value_type == "string":
        if not isinstance(value, str):
            return None
        normalized = value.strip()
        return normalized if 0 < len(normalized) <= 200 else None

    if not isinstance(value, list) or not 1 <= len(value) <= 10:
        return None
    items: list[str] = []
    for item in value:
        if not isinstance(item, str):
            return None
        normalized = item.strip()
        if not 0 < len(normalized) <= 100:
            return None
        if normalized not in items:
            items.append(normalized)
    return items


def parse_memory_operations(raw_content: str, *, user_text: str) -> list[MemoryOperation]:
    """校验辅助模型输出，只返回词表内、有原文证据的高置信操作。"""
    text = raw_content.strip()
    if text.startswith("```"):
        text = text.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        return []
    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, dict) or not isinstance(payload.get("operations"), list):
        return []

    operations: list[MemoryOperation] = []
    for item in payload["operations"]:
        if not isinstance(item, dict) or item.get("confidence") != "high":
            continue
        action = item.get("action")
        key = item.get("key")
        evidence = item.get("evidence")
        if (
            not isinstance(action, str)
            or action not in {"upsert", "delete"}
            or not isinstance(key, str)
            or key not in MEMORY_KEY_SPECS
        ):
            continue
        if not isinstance(evidence, str) or not evidence.strip() or evidence.strip() not in user_text:
            continue
        if action == "delete":
            operations.append(MemoryOperation("delete", key, None, evidence.strip()))
            continue
        value = _normalize_value(key, item.get("value"))
        if value is not None:
            operations.append(MemoryOperation("upsert", key, value, evidence.strip()))
    return operations


def inject_memory_into_messages(
    messages: Sequence[BaseMessage],
    memory_block: str,
) -> list[BaseMessage]:
    """把记忆块追加到最新用户消息的内存副本，不改动原始状态。"""
    block = memory_block.strip()
    if not block:
        return list(messages)

    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not isinstance(message, HumanMessage):
            continue
        content = str(message.content or "").rstrip()
        updated = message.model_copy(
            update={"content": f"{content}\n\n{block}" if content else block}
        )
        return [*messages[:index], updated, *messages[index + 1 :]]

    return list(messages)
