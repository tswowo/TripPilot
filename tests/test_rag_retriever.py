"""RAG 双路混合召回、RRF 倒数秩融合、SQL 索引编译校验、百炼 Rerank 与 search_travel_guides 工具单元测试。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy.dialects import postgresql

from trippilot.config import get_settings
from trippilot.rag import retriever as retriever_mod
from trippilot.rag.embeddings import EmbeddingError
from trippilot.rag.rerank import DashScopeRerankClient, RerankError, RerankItem
from trippilot.rag.retriever import (
    RetrievedChunk,
    build_lexical_recall_stmt,
    build_vector_recall_stmt,
    escape_like_pattern,
    extract_query_keywords,
    hybrid_retrieve_guides,
    normalize_city_variants,
    rrf_fuse_candidates,
)
from trippilot.tools.guide_rag import build_guide_rag_tools, format_retrieved_chunks


def _make_chunk(
    chunk_id: int,
    *,
    title: str = "南京深度避坑攻略",
    heading_path: str = "景区规则 > 南京博物院",
    content: str = "南京博物院需提前7天18:00在官方小程序实名预约，周一闭馆。",
    lexical_score: float = 0.0,
    vector_score: float = 0.0,
) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=chunk_id,
        doc_id=f"doc_{chunk_id}",
        chunk_no=1,
        city="南京",
        category="景区规则",
        title=title,
        source_id=f"nj_guide_{chunk_id}",
        source_url="https://example.com/guide",
        heading_path=heading_path,
        content=content,
        lexical_score=lexical_score,
        vector_score=vector_score,
    )


def test_normalize_city_variants_and_extract_keywords():
    assert set(normalize_city_variants("南京")) == {"南京", "南京市"}
    assert set(normalize_city_variants("南京市")) == {"南京", "南京市"}
    # 验证不误切 '浦东新区'、'延边朝鲜族自治州'
    assert "浦东新区" in normalize_city_variants("浦东新区")
    assert "浦东新" not in normalize_city_variants("浦东新区")
    assert set(normalize_city_variants("香港特别行政区")) == {"香港", "香港特别行政区"}
    assert normalize_city_variants("") == ()

    # 验证 '18:00' 保持完整（不被拆成 '18' 和 '00'），且无空格中文问句能剥离疑问虚词
    kws = extract_query_keywords("南京博物院，预约 18:00 科巷美食！")
    assert "18:00" in kws
    assert "00" not in kws
    assert "南京博物院" in kws
    assert "科巷美食" in kws

    cjk_kws = extract_query_keywords("请问南京博物院什么时候放票周一闭馆吗")
    assert "南京博物院" in cjk_kws
    assert "放票周一" in cjk_kws or "放票" in cjk_kws


def test_escape_like_pattern_order():
    # 反斜杠必须先转义，防止尾部反斜杠吃掉闭合 %
    assert escape_like_pattern(r"100%_test\end") == r"100\%\_test\\end"


def test_vector_query_compiles_bare_hnsw_order_by():
    """验证向量检索 SQL 编译结果：ORDER BY 必须为裸 `<=>` 操作符（不含 CAST 与第二排序列），确保命中 HNSW 索引。"""
    stmt = build_vector_recall_stmt([0.1] * 1024, city="南京", limit=20)
    compiled_sql = str(stmt.compile(dialect=postgresql.dialect()))

    assert "ORDER BY trippilot_guide_chunks.embedding <=>" in compiled_sql
    assert "ORDER BY CAST(" not in compiled_sql
    # 确保 ORDER BY 子句中没有附加第二排序列打断 HNSW 索引扫描
    order_clause = compiled_sql.split("ORDER BY", 1)[1].split("LIMIT", 1)[0]
    assert "," not in order_clause


def test_lexical_query_uses_indexed_columns_and_escapes():
    """验证字面检索 SQL 编译结果：直接针对 heading_path 与 content 单列使用 `<%` 与 `ILIKE ... ESCAPE` 以命中 GIN 索引。"""
    stmt = build_lexical_recall_stmt("南京博物院 18:00", city="南京", limit=20)
    compiled_sql = str(stmt.compile(dialect=postgresql.dialect()))

    assert "trippilot_guide_chunks.heading_path <%" in compiled_sql
    assert "trippilot_guide_chunks.content <%" in compiled_sql
    assert "ILIKE" in compiled_sql
    assert "ESCAPE" in compiled_sql


def test_rrf_fuse_candidates_dual_hit_outranks_single_hit():
    """验证 RRF (k=60) 倒数秩融合：双路同时命中的切片（字面第2 + 向量第2）总分高于单路第1，且单路内重复 ID 自动去重。"""
    c_lex_only = _make_chunk(101, content="仅字面路第1名", lexical_score=0.9)
    c_both = _make_chunk(102, content="双路均排第2名", lexical_score=0.7, vector_score=0.85)
    c_vec_only = _make_chunk(103, content="仅向量路第1名", vector_score=0.92)

    # 故意在 lexical_hits 中塞入重复的 c_lex_only 测试防重复刷分
    lexical_hits = [c_lex_only, c_lex_only, c_both]
    vector_hits = [c_vec_only, c_both]

    fused = rrf_fuse_candidates(lexical_hits, vector_hits, rrf_k=60)
    assert [c.chunk_id for c in fused] == [102, 103, 101]

    top = fused[0]
    assert top.chunk_id == 102
    assert top.lexical_rank == 2
    assert top.vector_rank == 2
    assert pytest.approx(top.rrf_score, rel=1e-6) == (1.0 / 62.0) + (1.0 / 62.0)


@pytest.mark.asyncio
async def test_dashscope_rerank_client_parses_native_response_and_400_detail(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-dash-key")
    get_settings.cache_clear()

    captured_payload: dict[str, Any] = {}

    async def _handler(request: httpx.Request) -> httpx.Response:
        captured_payload.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "output": {
                    "results": [
                        {"index": 1, "relevance_score": 0.965},
                        {"index": 0, "relevance_score": 0.412},
                    ]
                }
            },
        )

    client = DashScopeRerankClient(transport=httpx.MockTransport(_handler))
    items = await client.rerank(
        query="南京博物院几点放票",
        documents=["夫子庙游船攻略", "南博提前7天18:00放票"],
        top_n=2,
    )

    assert captured_payload["model"] == "gte-rerank"
    assert captured_payload["input"]["query"] == "南京博物院几点放票"
    assert captured_payload["parameters"]["top_n"] == 2
    assert [it.index for it in items] == [1, 0]
    assert pytest.approx(items[0].relevance_score) == 0.965

    # 验证 HTTP 400 时透出百炼 code / message 错误详情
    async def _err_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"code": "InvalidParameter", "message": "document length exceeds limit"},
        )

    err_client = DashScopeRerankClient(transport=httpx.MockTransport(_err_handler), max_retries=0)
    with pytest.raises(RerankError, match="InvalidParameter：document length exceeds limit"):
        await err_client.rerank(query="测试", documents=["文档1"])

    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_hybrid_retrieve_guides_end_to_end_and_rerank_fallback(
    monkeypatch: pytest.MonkeyPatch,
):
    c1 = _make_chunk(1, content="夫子庙小吃避坑指南", lexical_score=0.8)
    c2 = _make_chunk(2, content="南京博物院提前7天18:00放票", vector_score=0.88)
    c3 = _make_chunk(3, content="中山陵音乐台喂鸽子动线", vector_score=0.75)

    async def _fake_lex(*_args: Any, **_kwargs: Any) -> list[RetrievedChunk]:
        return [c1, c2]

    async def _fake_vec(*_args: Any, **_kwargs: Any) -> list[RetrievedChunk]:
        return [c2, c3]

    monkeypatch.setattr(retriever_mod, "recall_lexical_chunks", _fake_lex)
    monkeypatch.setattr(retriever_mod, "recall_vector_chunks", _fake_vec)

    class _FakeEmbClient:
        async def embed_texts(self, _texts: Any) -> list[list[float]]:
            return [[0.1] * 1024]

    class _FakeRerankClient:
        async def rerank(self, **_kwargs: Any) -> list[RerankItem]:
            return [
                RerankItem(index=2, relevance_score=0.98),
                RerankItem(index=0, relevance_score=0.89),
            ]

    hits = await hybrid_retrieve_guides(
        "南京博物院与中山陵路线",
        city="南京",
        top_k=2,
        embedding_client=_FakeEmbClient(),  # type: ignore[arg-type]
        rerank_client=_FakeRerankClient(),  # type: ignore[arg-type]
    )
    assert [h.chunk_id for h in hits] == [3, 2]
    assert hits[0].rerank_score == 0.98

    class _FailingEmbClient:
        async def embed_texts(self, _texts: Any) -> list[list[float]]:
            raise EmbeddingError("模拟 Embedding 超时")

    class _FailingRerankClient:
        async def rerank(self, **_kwargs: Any) -> list[RerankItem]:
            raise RerankError("模拟 Rerank 503")

    fallback_hits = await hybrid_retrieve_guides(
        "南京博物院放票",
        city="南京",
        top_k=2,
        embedding_client=_FailingEmbClient(),  # type: ignore[arg-type]
        rerank_client=_FailingRerankClient(),  # type: ignore[arg-type]
    )
    assert [h.chunk_id for h in fallback_hits] == [1, 2]


@pytest.mark.asyncio
async def test_search_travel_guides_tool_output_format(monkeypatch: pytest.MonkeyPatch):
    c = _make_chunk(7, content="科巷许阿姨青团与陶记正宗德州扒鸡必吃")

    async def _fake_hybrid(**_kwargs: Any) -> list[RetrievedChunk]:
        return [c]

    monkeypatch.setattr("trippilot.tools.guide_rag.hybrid_retrieve_guides", _fake_hybrid)

    tools = build_guide_rag_tools()
    assert len(tools) == 1
    rag_tool = tools[0]
    assert rag_tool.name == "search_travel_guides"

    out_str = await rag_tool.ainvoke({"query": "科巷美食推荐", "city": "南京", "top_k": 3})
    payload = json.loads(out_str)
    assert payload["count"] == 1
    assert payload["hits"][0]["source_id"] == "nj_guide_7"
    assert "许阿姨青团" in payload["hits"][0]["content"]

    empty_str = format_retrieved_chunks([], query="不存在的景点", city="南京")
    empty_payload = json.loads(empty_str)
    assert empty_payload["count"] == 0
    assert "暂未命中" in empty_payload["notice"]
