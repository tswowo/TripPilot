"""百炼 gte-rerank Cross-Encoder 重排客户端（含在线短超时、输入长度护栏与错误详情解析）。"""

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
DEFAULT_INTL_RERANK_URL = (
    "https://dashscope-intl.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
)

# 在线对话检索专用的短超时与重试上限（失败时由上层 RRF 0 中断兜底，避免阻塞用户等待）
ONLINE_RERANK_TIMEOUT_S = 5.0
ONLINE_RERANK_MAX_RETRIES = 1

# 百炼 Rerank 单条文本与批次安全护栏（防止超 Token 触发 HTTP 400）
MAX_RERANK_QUERY_CHARS = 500
MAX_RERANK_DOC_CHARS = 2000
MAX_RERANK_BATCH_DOCS = 50


class RerankError(RuntimeError):
    """百炼 Rerank 服务调用异常。"""


@dataclass(frozen=True, slots=True)
class RerankItem:
    """单条重排打分结果。"""

    index: int
    relevance_score: float


def _resolve_rerank_url(dashscope_base_url: str) -> str:
    base = (dashscope_base_url or "").strip().rstrip("/")
    if "dashscope-intl.aliyuncs.com" in base:
        return DEFAULT_INTL_RERANK_URL
    if not base or "dashscope.aliyuncs.com" in base:
        return DEFAULT_DASH_RERANK_URL
    return f"{base}/rerank"


def _bad_request_detail(response: httpx.Response) -> str:
    """提取百炼非 2xx 响应中的 code / message 错误详情。"""
    try:
        body: Any = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    # 兼容百炼原生顶层 {"code": "...", "message": "..."} 与 {"error": {"code": ..., "message": ...}}
    err_obj = body.get("error") if isinstance(body.get("error"), dict) else body
    parts = [
        val.strip()
        for key in ("code", "message")
        if isinstance(val := err_obj.get(key), str) and val.strip()
    ]
    return "：".join(parts)[:300]


class DashScopeRerankClient:
    """阿里云百炼 gte-rerank Cross-Encoder 异步客户端。"""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = ONLINE_RERANK_TIMEOUT_S,
        max_retries: int = ONLINE_RERANK_MAX_RETRIES,
    ) -> None:
        self._transport = transport
        self._timeout_s = timeout_s
        self._max_retries = max(0, max_retries)

    async def rerank(
        self,
        *,
        query: str,
        documents: Sequence[str],
        top_n: int = 5,
    ) -> list[RerankItem]:
        cleaned_query = (query or "").strip()[:MAX_RERANK_QUERY_CHARS]
        if not cleaned_query or not documents:
            return []

        capped_docs = [
            (doc or "").strip()[:MAX_RERANK_DOC_CHARS] or " "
            for doc in list(documents)[:MAX_RERANK_BATCH_DOCS]
        ]

        settings = get_settings()
        if not settings.dashscope_api_key:
            raise RerankError("未配置 DASHSCOPE_API_KEY")

        effective_top_n = max(1, min(top_n, len(capped_docs)))
        payload: dict[str, Any] = {
            "model": settings.rerank_model,
            "input": {
                "query": cleaned_query,
                "documents": capped_docs,
            },
            "parameters": {
                "top_n": effective_top_n,
                "return_documents": False,
            },
        }
        headers = {"Authorization": f"Bearer {settings.dashscope_api_key}"}
        url = _resolve_rerank_url(settings.dashscope_base_url)

        async with httpx.AsyncClient(
            timeout=min(settings.request_timeout_s, self._timeout_s),
            trust_env=False,
            transport=self._transport,
        ) as client:
            for attempt in range(self._max_retries + 1):
                try:
                    response = await client.post(url, json=payload, headers=headers)
                except httpx.RequestError as exc:
                    if attempt < self._max_retries:
                        await asyncio.sleep(min(2**attempt, 2))
                        continue
                    raise RerankError("Rerank 服务连接失败") from exc

                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < self._max_retries:
                        await asyncio.sleep(min(2**attempt, 2))
                        continue
                    raise RerankError(f"Rerank 服务暂时不可用（HTTP {response.status_code}）")

                if not response.is_success:
                    if response.status_code in (401, 403):
                        raise RerankError("Rerank 服务鉴权失败")
                    detail = _bad_request_detail(response)
                    suffix = f"：{detail}" if detail else ""
                    raise RerankError(f"Rerank 请求失败（HTTP {response.status_code}）{suffix}")

                try:
                    body: Any = response.json()
                    return _parse_rerank_results(body, total_docs=len(capped_docs))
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
