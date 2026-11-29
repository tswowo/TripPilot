"""LangGraph 状态图拓扑组装器（寒暄拦截 -> Core Agent -> Evaluator）。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from trippilot.config import get_settings
from trippilot.graph.evaluator import (
    aevaluate_itinerary,
    build_self_healing_prompt,
)
from trippilot.graph.intent import is_obvious_chitchat
from trippilot.graph.llm import (
    build_chat_only_model,
    build_model_pair,
    build_summarizer_model,
)
from trippilot.graph.prompts import CHITCHAT_SYSTEM_PROMPT, SYSTEM_PROMPT
from trippilot.memory.contracts import inject_memory_into_messages
from trippilot.middlewares import (
    MAX_TOOL_OUTPUT_CHARS,
    acompact_messages_if_needed,
    patch_dangling_tool_calls,
)
from trippilot.middlewares import (
    normalize_tool_content as _normalize_tool_content,
)
from trippilot.middlewares import (
    unwrap_mcp_tool_call as _unwrap_mcp_tool_call,
)
from trippilot.tools.bundles import bundle_runtime_tools
from trippilot.tools.deepseek_web import build_deepseek_web_tools


class TripPilotState(MessagesState):
    """扩展自 MessagesState 的编排状态。"""

    intent_info: dict[str, Any]
    eval_retry_count: int
    eval_feedback: str
    eval_issues: list[str]


def _looks_like_itinerary(messages: Sequence[Any]) -> bool:
    latest_ai = next(
        (
            message
            for message in reversed(messages)
            if isinstance(message, AIMessage) and not message.tool_calls
        ),
        None,
    )
    if latest_ai is None:
        return False

    text = str(latest_ai.content or "").strip()
    if len(text) < 40:
        return False

    signals = ("行程", "路线", "预算", "第一天", "第二天", "Day 1", "Day 2", "住宿")
    return sum(signal in text for signal in signals) >= 2


def build_graph(
    checkpointer: BaseCheckpointSaver | None = None,
    tools: Sequence[BaseTool] | None = None,
):
    settings = get_settings()
    raw_tools = list(build_deepseek_web_tools(settings) if tools is None else tools)
    active_tools = bundle_runtime_tools(raw_tools)

    fast_model, thinking_model = build_model_pair(settings, active_tools)
    chat_only_model = build_chat_only_model(settings)
    summarizer_model = build_summarizer_model(settings)

    def intent_router(state: TripPilotState):
        """高精度寒暄拦截；其余请求默认进入带全部工具的主模型。"""
        is_chitchat = is_obvious_chitchat(state["messages"])
        return {
            "intent_info": {"intent": "chitchat" if is_chitchat else "agent"},
            "eval_retry_count": 0,
            "eval_feedback": "",
            "eval_issues": [],
        }

    async def call_model(state: TripPilotState, config: RunnableConfig):
        """单主规划 ReAct 核心节点（固定挂载打包后的高层复合工具，100% 保护 Prefix KV Cache）。"""
        # 1. 悬空 tool_calls 自愈
        healed_history = patch_dangling_tool_calls(state["messages"])
        intent_info = state.get("intent_info") or {}
        intent_type = intent_info.get("intent", "agent")
        system_prompt = CHITCHAT_SYSTEM_PROMPT if intent_type == "chitchat" else SYSTEM_PROMPT
        # 2. 锯齿形上下文压缩（仅在 HumanMessage 新轮次入口且超阈值时批量压缩，ReAct 多跳途中严格锁死前缀）
        compaction = await acompact_messages_if_needed(
            healed_history,
            system_prompt=system_prompt,
            summarizer_llm=summarizer_model,
        )
        model_messages = list(compaction.model_messages)
        memory_block = str(config.get("configurable", {}).get("__memory_block") or "").strip()
        if intent_type != "chitchat" and memory_block:
            model_messages = inject_memory_into_messages(model_messages, memory_block)

        # 3. 若由后置 Evaluator 触发了自愈重排：
        #    - 强制使用无工具绑定的 chat_only_model 输出修正说明段落，杜绝自愈中途再次发起 tool_calls；
        #    - 复用上一条 AIMessage 的 id 将修正段落原地合并进该条 AIMessage，彻底避免在 Checkpoint 中留下连续两条 AIMessage！
        eval_feedback = str(state.get("eval_feedback") or "").strip()
        if eval_feedback:
            healing_prompt = build_self_healing_prompt(
                eval_feedback,
                state.get("eval_issues") or [],
            )
            healing_messages = [*model_messages, HumanMessage(content=healing_prompt)]
            patch_resp = await chat_only_model.ainvoke(healing_messages)
            patch_text = str(getattr(patch_resp, "content", "") or "").strip()

            prev_ai = next(
                (m for m in reversed(healed_history) if isinstance(m, AIMessage) and not m.tool_calls),
                None,
            )
            if prev_ai is not None and getattr(prev_ai, "id", None) and patch_text:
                merged_content = f"{str(prev_ai.content or '').rstrip()}\n\n{patch_text}"
                merged_msg = prev_ai.model_copy(update={"content": merged_content})
                return {
                    "messages": [*compaction.state_updates, merged_msg],
                    "eval_feedback": "",
                }
            return {
                "messages": [*compaction.state_updates, patch_resp],
                "eval_feedback": "",
            }

        if intent_type == "chitchat" or not active_tools:
            chosen_model = chat_only_model
        else:
            thinking = bool(config.get("configurable", {}).get("thinking", False))
            chosen_model = thinking_model if thinking else fast_model

        response = await chosen_model.ainvoke(model_messages)
        return {
            "messages": [*compaction.state_updates, response],
            "eval_feedback": "",
        }

    def route_after_model(state: TripPilotState) -> str:
        messages = state.get("messages") or []
        if messages:
            last_msg = messages[-1]
            if (
                isinstance(last_msg, AIMessage)
                and getattr(last_msg, "tool_calls", None)
                and active_tools
            ):
                return "tools"

        retry_count = int(state.get("eval_retry_count") or 0)
        if retry_count < 1 and _looks_like_itinerary(messages):
            return "evaluator"
        return END

    async def evaluator_node(state: TripPilotState):
        """后置独立行程质检打分节点（核验闭馆日冲突、预算透支、时刻表冲突）。"""
        eval_res = await aevaluate_itinerary(
            state["messages"],
            intent_info=state.get("intent_info"),
            evaluator_llm=summarizer_model,
        )
        if eval_res.passed:
            return {
                "eval_feedback": "",
                "eval_issues": [],
            }
        return {
            "eval_retry_count": int(state.get("eval_retry_count") or 0) + 1,
            "eval_feedback": eval_res.fix_instruction,
            "eval_issues": eval_res.issues,
            "validation_errors": eval_res.issues,
        }

    def route_after_evaluator(state: TripPilotState) -> str:
        if str(state.get("eval_feedback") or "").strip():
            return "model"
        return END

    graph = StateGraph(TripPilotState)
    graph.add_node("intent_router", intent_router)
    graph.add_node("model", call_model)
    graph.add_node("evaluator", evaluator_node)

    graph.add_edge(START, "intent_router")
    graph.add_edge("intent_router", "model")

    if active_tools:
        graph.add_node(
            "tools",
            ToolNode(
                active_tools,
                handle_tool_errors=True,
                awrap_tool_call=_unwrap_mcp_tool_call,
            ),
        )
        graph.add_conditional_edges(
            "model",
            route_after_model,
            {"tools": "tools", "evaluator": "evaluator", END: END},
        )
        graph.add_edge("tools", "model")
    else:
        graph.add_conditional_edges(
            "model",
            route_after_model,
            {"evaluator": "evaluator", END: END},
        )

    graph.add_conditional_edges(
        "evaluator",
        route_after_evaluator,
        {"model": "model", END: END},
    )

    return graph.compile(checkpointer=checkpointer)


__all__ = [
    "MAX_TOOL_OUTPUT_CHARS",
    "SYSTEM_PROMPT",
    "TripPilotState",
    "_normalize_tool_content",
    "_unwrap_mcp_tool_call",
    "build_graph",
    "patch_dangling_tool_calls",
]
