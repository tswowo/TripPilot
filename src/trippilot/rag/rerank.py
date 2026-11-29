"""百炼 gte-rerank Cross-Encoder 重排客户端（含指数退避重试与异常脱敏）。"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from trippilot.config import get_settings

DEFAULT_DASH_RERANK_URL = (
    "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
)


class RerankError(RuntimeError):
    """百炼 Rerank 服务调用异常。"""


@dataclass(frozen=True, slots=True)
class RerankItem:
    """单条重排打分结果。"""

    index: int
    relevance_score: float


def _resolve_rerank_url(dashscope_base_url: str) -> str:
    base = (dashscope_base_url or "").strip().rstrip("/")
    if not base or "dashscope.aliyuncs.com" in base:
        return DEFAULT_DASH_RERANK_URL
    return f"{base}/rerank"


class DashScopeRerankClient:
    """阿里云百炼 gte-rerank Cross-Encoder 异步客户端。"""

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def rerank(
        self,
        *,
        query: str,
        documents: Sequence[str],
        top_n: int = 5,
    ) -> list[RerankItem]:
        cleaned_query = (query or "").strip()
        if not cleaned_query or not documents:
            return []

        settings = get_settings()
        if not settings.dashscope_api_key:
            raise RerankError("未配置 DASHSCOPE_API_KEY")

        effective_top_n = max(1, min(top_n, len(documents)))
        payload: dict[str, Any] = {
            "model": settings.rerank_model,
            "input": {
                "query": cleaned_query,
                "documents": list(documents),
            },
            "parameters": {
                "top_n": effective_top_n,
                "return_documents": False,
            },
        }
        headers = {"Authorization": f"Bearer {settings.dashscope_api_key}"}
        url = _resolve_rerank_url(settings.dashscope_base_url)

        async with httpx.AsyncClient(
            timeout=min(settings.request_timeout_s, 15.0),
            trust_env=False,
            transport=self._transport,
        ) as client:
            for attempt in range(settings.embedding_max_retries + 1):
                try:
                    response = await client.post(url, json=payload, headers=headers)
                except httpx.RequestError as exc:
                    if attempt < settings.embedding_max_retries:
                        await asyncio.sleep(min(2**attempt, 4))
                        continue
                    raise RerankError("Rerank 服务连接失败") from exc

                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < settings.embedding_max_retries:
                        await asyncio.sleep(min(2**attempt, 4))
                        continue
                    raise RerankError(f"Rerank 服务暂时不可用（HTTP {response.status_code}）")

                if not response.is_success:
                    if response.status_code in (401, 403):
                        raise RerankError("Rerank 服务鉴权失败")
                    raise RerankError(f"Rerank 请求失败（HTTP {response.status_code}）")

                try:
                    body: Any = response.json()
                    return _parse_rerank_results(body, total_docs=len(documents))
                except (ValueError, TypeError, KeyError) as exc:
                    raise RerankError("Rerank 响应格式无效") from exc

        raise AssertionError("unreachable")


def _parse_rerank_results(body: Any, *, total_docs: int) -> list[RerankItem]:
    """解析百炼原生 output.results 或兼容网关 results 重排列表。"""
    if not isinstance(body, dict):
        raise TypeError("invalid rerank response body")

    raw_results = None
    output = body.get("output")
    if isinstance(output, dict) and isinstance(output.get("results"), list):
        raw_results = output["results"]
    elif isinstance(body.get("results"), list):
        raw_results = body["results"]

    if not isinstance(raw_results, list):
        raise TypeError("missing results array in rerank response")

    parsed: list[RerankItem] = []
    seen_indices: set[int] = set()
    for item in raw_results:
        if not isinstance(item, dict):
            raise TypeError("invalid rerank item")
        idx = item.get("index")
        score = item.get("relevance_score")
        if type(idx) is not int or not (0 <= idx < total_docs) or idx in seen_indices:
            raise ValueError("invalid rerank index")
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            raise TypeError("invalid relevance_score")
        score_f = float(score)
        if not math.isfinite(score_f):
            raise ValueError("non-finite relevance_score")
        seen_indices.add(idx)
        parsed.append(RerankItem(index=idx, relevance_score=score_f))

    parsed.sort(key=lambda r: r.relevance_score, reverse=True)
    return parsed
