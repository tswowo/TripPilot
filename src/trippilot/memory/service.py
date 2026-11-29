"""会话后异步提炼用户长期偏好。"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import Runnable

from trippilot.db import memory_repo
from trippilot.graph.intent import is_obvious_chitchat
from trippilot.memory.contracts import (
    MEMORY_KEY_SPECS,
    format_memory_block,
    parse_memory_operations,
)

logger = logging.getLogger(__name__)

INTERNAL_LLM_TAG = "internal_llm"
_background_tasks: set[asyncio.Task[int]] = set()
_user_locks: dict[int, asyncio.Lock] = {}


def _build_extraction_messages(*, user_text: str, assistant_text: str) -> list[Any]:
    key_lines = []
    for key, spec in MEMORY_KEY_SPECS.items():
        aliases = "、".join(spec.aliases)
        key_lines.append(
            f"- {key}｜{spec.label}｜{spec.description}｜值类型={spec.value_type}｜常见表达={aliases}"
        )
    system_prompt = (
        "你是 TripPilot 用户长期记忆提取器。只从用户明确表达的内容中提炼跨会话仍然成立的稳定偏好。\n"
        "允许使用的 memory_key 如下，禁止创造新 key：\n"
        + "\n".join(key_lines)
        + "\n\n规则：\n"
        "1. 只输出一个 JSON 对象，格式为 {\"operations\": [...]}，不要回答用户；\n"
        "2. operation.action 只能是 upsert 或 delete；\n"
        "3. upsert 必须提供符合值类型的 value；delete 的 value 设为 null；\n"
        "4. evidence 必须是用户原文中逐字出现的片段，禁止改写或编造；\n"
        "5. 只有用户明确表达且置信度为 high 时才输出，否则 operations 为空；\n"
        "6. 不记录本次行程的临时日期、航班、酒店、价格等信息；\n"
        "7. 不根据工具返回、助手推测或对话上下文推断用户偏好；\n"
        "8. 用户明确要求忘记某项偏好时，输出对应 key 的 delete。"
    )
    dialogue = (
        f"【用户原文】\n{user_text.strip()}\n\n"
        f"【助手回复】\n{assistant_text.strip()}"
    )
    return [SystemMessage(content=system_prompt), HumanMessage(content=dialogue)]


async def load_user_memory_block(*, user_id: int) -> str:
    """召回当前用户有效记忆，召回失败时降级为无记忆视图。"""
    try:
        memories = await memory_repo.list_active_user_memories(user_id=user_id)
        return format_memory_block(memories)
    except Exception as exc:  # noqa: BLE001
        logger.warning("长期记忆召回失败，降级为无记忆视图: %s", exc)
        return ""


async def extract_and_apply_memories(
        *,
        user_id: int,
        user_text: str,
        assistant_text: str,
        turn_id: uuid.UUID,
        conversation_id: uuid.UUID,
        extractor_llm: Runnable,
) -> int:
    """提取并落库长期记忆，任何失败都被隔离，不影响聊天主流程。"""
    if not user_text.strip() or not assistant_text.strip():
        return 0
    lock = _user_locks.setdefault(user_id, asyncio.Lock())
    async with lock:
        try:
            response = await extractor_llm.ainvoke(
                _build_extraction_messages(user_text=user_text, assistant_text=assistant_text),
                config={"tags": [INTERNAL_LLM_TAG]},
            )
            operations = parse_memory_operations(
                str(getattr(response, "content", "") or ""),
                user_text=user_text,
            )
            if not operations:
                return 0
            await memory_repo.apply_memory_operations(
                user_id=user_id,
                operations=operations,
                turn_id=turn_id,
                conversation_id=conversation_id,
            )
            return len(operations)
        except Exception as exc:  # noqa: BLE001
            logger.warning("长期记忆提取失败，已忽略: %s", exc)
            return 0


def _on_task_done(task: asyncio.Task[int]) -> None:
    _background_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("长期记忆后台任务异常", exc_info=(type(exc), exc, exc.__traceback__))


def schedule_memory_extraction(
        *,
        user_id: int,
        user_text: str,
        assistant_text: str,
        turn_id: uuid.UUID,
        conversation_id: uuid.UUID,
        extractor_llm: Runnable | None,
) -> asyncio.Task[int] | None:
    """在正常轮次结束后调度一次后台提取，寒暄和空回复直接跳过。"""
    if extractor_llm is None or is_obvious_chitchat([HumanMessage(content=user_text)]):
        return None
    task = asyncio.create_task(
        extract_and_apply_memories(
            user_id=user_id,
            user_text=user_text,
            assistant_text=assistant_text,
            turn_id=turn_id,
            conversation_id=conversation_id,
            extractor_llm=extractor_llm,
        ),
        name=f"memory-extract-{turn_id}",
    )
    _background_tasks.add(task)
    task.add_done_callback(_on_task_done)
    return task


async def shutdown_memory_tasks() -> None:
    """应用停机时先取消并等待全部记忆任务，避免数据库引擎提前释放。"""
    tasks = list(_background_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
