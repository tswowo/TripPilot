"""旅行攻略知识库混合检索工具（@tool("search_travel_guides")）。

对外暴露单一高层工具 `search_travel_guides`：
内部执行 PostgreSQL 元数据预过滤 -> pg_trgm 字面 + pgvector 向量双路召回 -> RRF (k=60) 倒数秩融合 -> 百炼 gte-rerank 精排。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, Field

from trippilot.config import Settings, get_settings
from trippilot.rag.retriever import RetrievedChunk, hybrid_retrieve_guides

logger = logging.getLogger(__name__)


class SearchTravelGuidesInput(BaseModel):
    """内部旅行攻略知识库混合检索入参。"""

    query: str = Field(
        ...,
        description=(
            "检索关键词或具体问题，例如：'南京博物院 预约 放票时间 精华动线'、"
            "'夫子庙 秦淮小吃 避坑 科巷美食'、'总统府 游览路线 注意事项'。"
        ),
    )
    city: str = Field(
        default="",
        description="目标城市名称（如 '南京'、'上海'）。填写城市名可精准过滤该城市的专属攻略。",
    )
    category: str = Field(
        default="",
        description="可选攻略分类过滤：'景区规则'、'美食避坑'、'动线指南' 或 '其他'（不确定时留空即可检索全部分类）。",
    )
    top_k: int = Field(
        default=5,
        ge=1,
        le=10,
        description="返回的最相关攻略切片条数（1~10，默认 5）。",
    )


MAX_SINGLE_CHUNK_CHARS = 900


def format_retrieved_chunks(
    chunks: list[RetrievedChunk],
    *,
    query: str,
    city: str = "",
) -> str:
    """将重排后的攻略切片列表格式化为带 [source_id] 溯源标签的精简 JSON 字符串（单块长度受控，防止 JSON 被外层中间件截断破损）。"""
    if not chunks:
        hint_city = f"（城市：{city}）" if city else ""
        return json.dumps(
            {
                "query": query,
                "city": city,
                "count": 0,
                "hits": [],
                "notice": f"内部攻略知识库暂未命中相关条目{hint_city}，请改用 discover_places 或 web_search 获取外部信息。",
            },
            ensure_ascii=False,
        )

    hits: list[dict[str, Any]] = []
    for idx, c in enumerate(chunks, start=1):
        content_text = (
            f"{c.content[:MAX_SINGLE_CHUNK_CHARS]}…"
            if len(c.content) > MAX_SINGLE_CHUNK_CHARS
            else c.content
        )
        item: dict[str, Any] = {
            "rank": idx,
            "source_id": c.source_id or c.doc_id,
            "title": c.title,
            "city": c.city,
            "category": c.category,
            "heading_path": c.heading_path,
            "content": content_text,
            "rrf_score": round(c.rrf_score, 5),
        }
        if c.rerank_score is not None:
            item["rerank_score"] = round(c.rerank_score, 4)
        if c.source_url:
            item["source_url"] = c.source_url
        hits.append(item)

    return json.dumps(
        {
            "query": query,
            "city": city,
            "count": len(hits),
            "hits": hits,
        },
        ensure_ascii=False,
    )


def build_guide_rag_tools(settings: Settings | None = None) -> list[BaseTool]:
    """构建挂载给 Agent 的内部旅行攻略知识库混合检索工具。"""
    _ = settings or get_settings()

    @tool("search_travel_guides", args_schema=SearchTravelGuidesInput)
    async def search_travel_guides(
        query: str,
        city: str = "",
        category: str = "",
        top_k: int = 5,
    ) -> str:
        """检索 TripPilot 内部高价值旅行攻略知识库（基于 pg_trgm 字面 + pgvector 向量双路召回、RRF 融合与百炼 gte-rerank 精排）。

        适用场景：
        1. 查询目的地景区的抢票/预约潜规则（如提前几天几点放票、周一闭馆、免预约通道）；
        2. 查询本地人推荐的地道美食红黑榜与景区餐饮避坑指南；
        3. 查询大型博物院/景区的馆内精华游览动线与省时路线。
        引用返回结果中的事实时，请在回答中标注对应的 `[source_id]` 或攻略标题。
        """
        try:
            chunks = await hybrid_retrieve_guides(
                query=query,
                city=city,
                category=category,
                top_k=top_k,
            )
            return format_retrieved_chunks(chunks, query=query, city=city)
        except Exception as exc:  # noqa: BLE001
            logger.warning("search_travel_guides 检索异常，返回降级提示: %s", exc)
            return json.dumps(
                {
                    "query": query,
                    "city": city,
                    "count": 0,
                    "hits": [],
                    "error": "内部攻略知识库当前不可用，请改用 web_search 或高德工具继续规划。",
                },
                ensure_ascii=False,
            )

    return [search_travel_guides]
