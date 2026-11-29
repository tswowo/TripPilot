"""PostgreSQL 双路混合召回（pg_trgm 字面 + pgvector 语义）、RRF 倒数秩融合与百炼 Rerank 精排引擎。

检索流水线（4 步）：
1. 【结构化元数据预过滤（Pre-filter）】：
   - 仅检索已完成向量化（`vector_status = 'completed'` 且 `embedding IS NOT NULL`）的攻略文档；
   - 按目的地城市 `city`（自动兼容 '南京' / '南京市' 归一化）与可选 `category` 精确过滤；
2. 【双路并发召回】：
   - 第一路（字面关键词路 Lexical Recall，Top-20）：直接命中 `heading_path` 与 `content` 单列 `gin_trgm_ops` 索引（`<%` 与 `ILIKE`），
     并按标题命中加权（标题权重 1.5x + 关键词命中加分）排序；
   - 第二路（稠密向量路 Dense Vector Recall，Top-20）：与第一路并发请求百炼 `text-embedding-v3` 生成 1024 维查询向量，
     通过裸 `ORDER BY embedding <=> query_vec` 命中 pgvector HNSW 索引；
3. 【RRF 倒数秩融合（Reciprocal Rank Fusion, k=60）】：
   - 按 `chunk_id` 去重合并两路排名：RRF_Score(c) = sum(1 / (60 + rank_i))，选出 RRF Top-15；
4. 【百炼 Cross-Encoder 精排】：
   - 对 RRF Top-15 执行交叉编码重打分，截取 Top-K（默认 Top-5）；
   - 若 Rerank 服务超时或不可用，0 中断无缝降级为直接返回 RRF Top-K。
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import Float, case, cast, func, or_, select
from sqlalchemy.sql import Select

from trippilot.db.models import Guide, GuideChunk
from trippilot.db.session import session_scope
from trippilot.rag.embeddings import DashScopeEmbeddingClient, EmbeddingError
from trippilot.rag.rerank import DashScopeRerankClient, RerankError

logger = logging.getLogger(__name__)

DEFAULT_RECALL_TOP_K = 20
DEFAULT_RRF_K = 60
DEFAULT_RERANK_POOL_SIZE = 15
DEFAULT_FINAL_TOP_K = 5

# 仅按空白与标点切分（不使用 \b，确保 '18:00'、'2026-11-29' 等时间/编号保持完整）
_TOKEN_SPLIT_RE = re.compile(r"[\s,，。!！?？、;；:：/\\|()（）\[\]【】\"'“”‘’]+")

# 中文自然语言问句常见疑问/连接虚词（用于从无空格长句如“南京博物院什么时候放票”中剥离出核心实体词）
_CJK_STOP_PHRASES: tuple[str, ...] = (
    "什么时候",
    "什么时间",
    "怎么样",
    "怎么走",
    "怎么去",
    "怎么预约",
    "怎么买",
    "有哪些",
    "有什么",
    "在哪里",
    "在哪儿",
    "需要提前",
    "要不要",
    "能不能",
    "可以吗",
    "闭馆吗",
    "开门吗",
    "好玩吗",
    "好吃吗",
    "请问",
    "帮我查",
    "为什么",
    "怎么",
    "什么",
    "哪些",
    "哪里",
    "多少",
    "几点",
    "攻略",
    "指南",
    "推荐",
    "注意",
    "事项",
    "附近",
    "的",
    "和",
    "与",
    "或",
    "吗",
    "呢",
)


@dataclass(frozen=True, slots=True)
class RetrievedChunk:
    """单条召回/重排后的攻略切片及溯源元数据。"""

    chunk_id: int
    doc_id: str
    chunk_no: int
    city: str
    category: str
    title: str
    source_id: str
    source_url: str
    heading_path: str
    content: str
    lexical_score: float = 0.0
    vector_score: float = 0.0
    lexical_rank: int | None = None
    vector_rank: int | None = None
    rrf_score: float = 0.0
    rerank_score: float | None = None


def normalize_city_variants(city: str | None) -> tuple[str, ...]:
    """将城市名归一化为常见变体集合（如 '南京' -> ('南京', '南京市')）。

    仅安全剥离末尾的 '市' 或 '特别行政区'，避免误切 '浦东新区'、'延边朝鲜族自治州' 等名称。
    """
    cleaned = (city or "").strip()
    if not cleaned:
        return ()
    if cleaned.endswith("特别行政区") and len(cleaned) > 5:
        base = cleaned[:-5]
        return tuple(sorted({cleaned, base}))
    if cleaned.endswith("市") and len(cleaned) > 2:
        base = cleaned[:-1]
        return tuple(sorted({cleaned, base}))
    return tuple(sorted({cleaned, f"{cleaned}市"}))


def escape_like_pattern(raw_keyword: str) -> str:
    """按顺序转义 LIKE / ILIKE 通配符（必须先转义反斜杠 `\\`，再转义 `%` 和 `_`）。"""
    return (
        raw_keyword.replace("\\", "\\\\")
        .replace("%", r"\%")
        .replace("_", r"\_")
    )


def extract_query_keywords(query: str, *, max_tokens: int = 6) -> list[str]:
    """从查询串中提取去重保序的核心实体关键词（保留 '18:00' 等时间格式，剥离中文疑问虚词）。"""
    cleaned = (query or "").strip()
    if not cleaned:
        return []

    # 1. 先提取形如 '18:00'、'08:30' 的完整时刻 token（带冒号，不被标点分割拆散）
    time_tokens = re.findall(r"\b\d{1,2}:\d{2}\b", cleaned)
    working = re.sub(r"\b\d{1,2}:\d{2}\b", " ", cleaned)

    # 2. 剥离常见中文疑问连接虚词，将无空格长句切开为核心实词片段
    for phrase in _CJK_STOP_PHRASES:
        if len(working) > len(phrase):
            working = working.replace(phrase, " ")

    raw_parts = [t.strip() for t in _TOKEN_SPLIT_RE.split(working) if t.strip()]

    tokens: list[str] = []
    seen: set[str] = set()
    for candidate in [*raw_parts, *time_tokens]:
        if len(candidate) >= 2 and candidate not in seen:
            seen.add(candidate)
            tokens.append(candidate)
            if len(tokens) >= max_tokens:
                break

    if not tokens:
        tokens.append(cleaned[:32])
    return tokens


def rrf_fuse_candidates(
    lexical_hits: Sequence[RetrievedChunk],
    vector_hits: Sequence[RetrievedChunk],
    *,
    rrf_k: int = DEFAULT_RRF_K,
    max_candidates: int = DEFAULT_RERANK_POOL_SIZE,
) -> list[RetrievedChunk]:
    """使用倒数秩融合（RRF, k=60）合并字面路与向量路召回结果（内置单路内部 chunk_id 去重防刷分）。"""
    merged_by_id: dict[int, RetrievedChunk] = {}
    rrf_scores: dict[int, float] = {}

    seen_lex: set[int] = set()
    lex_rank = 0
    for item in lexical_hits:
        cid = item.chunk_id
        if cid in seen_lex:
            continue
        seen_lex.add(cid)
        lex_rank += 1
        rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (1.0 / (rrf_k + lex_rank))
        merged_by_id[cid] = replace(
            item,
            lexical_rank=lex_rank,
            rrf_score=rrf_scores[cid],
        )

    seen_vec: set[int] = set()
    vec_rank = 0
    for item in vector_hits:
        cid = item.chunk_id
        if cid in seen_vec:
            continue
        seen_vec.add(cid)
        vec_rank += 1
        rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (1.0 / (rrf_k + vec_rank))
        if cid in merged_by_id:
            existing = merged_by_id[cid]
            merged_by_id[cid] = replace(
                existing,
                vector_score=max(existing.vector_score, item.vector_score),
                vector_rank=vec_rank,
                rrf_score=rrf_scores[cid],
            )
        else:
            merged_by_id[cid] = replace(
                item,
                vector_rank=vec_rank,
                rrf_score=rrf_scores[cid],
            )

    fused = list(merged_by_id.values())
    fused.sort(
        key=lambda c: (
            c.rrf_score,
            c.vector_score,
            c.lexical_score,
            -c.chunk_id,
        ),
        reverse=True,
    )
    return fused[: max(1, max_candidates)]


def _build_base_filter_conditions(
    *,
    city: str = "",
    category: str = "",
    user_id: int | None = None,
) -> list[Any]:
    """构建结构化元数据预过滤（Pre-filter）WHERE 条件列表。"""
    conditions: list[Any] = [
        Guide.vector_status == "completed",
        GuideChunk.embedding.is_not(None),
    ]
    city_variants = normalize_city_variants(city)
    if city_variants:
        conditions.append(Guide.city.in_(city_variants))
    if category.strip():
        conditions.append(Guide.category == category.strip())
    if user_id is not None:
        conditions.append(or_(Guide.user_id == user_id, Guide.user_id.is_(None)))
    return conditions


def build_lexical_recall_stmt(
    query: str,
    *,
    city: str = "",
    category: str = "",
    user_id: int | None = None,
    limit: int = DEFAULT_RECALL_TOP_K,
) -> Select[Any]:
    """构建第一路（字面路）SQLAlchemy 查询语句。

    - WHERE 条件仅对拥有独立 `gin_trgm_ops` 索引的 `heading_path` 和 `content` 列使用 `<%` 与 `ILIKE` 操作符，
      确保 PostgreSQL 规划器可执行 Bitmap Index Scan；
    - 排序分融合 `word_similarity` 与关键词命中加权（标题 `heading_path` 命中权重 1.5x）。
    """
    cleaned_query = (query or "").strip()
    conditions = _build_base_filter_conditions(city=city, category=category, user_id=user_id)

    keywords = extract_query_keywords(cleaned_query)
    indexable_clauses: list[Any] = [
        GuideChunk.heading_path.op("<%")(cleaned_query),
        GuideChunk.content.op("<%")(cleaned_query),
    ]
    bonus_exprs: list[Any] = []

    for kw in keywords:
        pattern = f"%{escape_like_pattern(kw)}%"
        h_hit = GuideChunk.heading_path.ilike(pattern, escape="\\")
        c_hit = GuideChunk.content.ilike(pattern, escape="\\")
        indexable_clauses.append(h_hit)
        indexable_clauses.append(c_hit)
        bonus_exprs.append(case((h_hit, 0.30), else_=0.0))
        bonus_exprs.append(case((c_hit, 0.15), else_=0.0))

    heading_sim = cast(func.word_similarity(cleaned_query, GuideChunk.heading_path), Float)
    content_sim = cast(func.word_similarity(cleaned_query, GuideChunk.content), Float)
    total_lex_score = heading_sim * 1.5 + content_sim
    for b_expr in bonus_exprs:
        total_lex_score = total_lex_score + b_expr

    return (
        select(
            GuideChunk.id,
            GuideChunk.doc_id,
            GuideChunk.chunk_no,
            Guide.city,
            Guide.category,
            Guide.title,
            Guide.source_id,
            Guide.source_url,
            GuideChunk.heading_path,
            GuideChunk.content,
            cast(total_lex_score, Float).label("lex_score"),
        )
        .join(Guide, Guide.doc_id == GuideChunk.doc_id)
        .where(*conditions, or_(*indexable_clauses))
        .order_by(total_lex_score.desc(), GuideChunk.id.asc())
        .limit(max(1, limit))
    )


def build_vector_recall_stmt(
    query_embedding: Sequence[float],
    *,
    city: str = "",
    category: str = "",
    user_id: int | None = None,
    limit: int = DEFAULT_RECALL_TOP_K,
) -> Select[Any]:
    """构建第二路（向量路）SQLAlchemy 查询语句。

    注意：`ORDER BY` 必须保持为裸的 `GuideChunk.embedding.cosine_distance(...)` 表达式（不套 CAST，不加第二排序列），
    否则 PostgreSQL 优化器无法命中 `idx_trippilot_guide_chunks_embedding_hnsw` HNSW 索引！
    """
    conditions = _build_base_filter_conditions(city=city, category=category, user_id=user_id)
    cosine_dist = GuideChunk.embedding.cosine_distance(list(query_embedding))

    return (
        select(
            GuideChunk.id,
            GuideChunk.doc_id,
            GuideChunk.chunk_no,
            Guide.city,
            Guide.category,
            Guide.title,
            Guide.source_id,
            Guide.source_url,
            GuideChunk.heading_path,
            GuideChunk.content,
            cosine_dist.label("cos_dist"),
        )
        .join(Guide, Guide.doc_id == GuideChunk.doc_id)
        .where(*conditions)
        .order_by(cosine_dist)
        .limit(max(1, limit))
    )


async def recall_lexical_chunks(
    query: str,
    *,
    city: str = "",
    category: str = "",
    user_id: int | None = None,
    limit: int = DEFAULT_RECALL_TOP_K,
) -> list[RetrievedChunk]:
    """第一路召回：基于单列 gin_trgm_ops 索引的字面匹配与标题加权召回。"""
    cleaned_query = (query or "").strip()
    if not cleaned_query:
        return []

    stmt = build_lexical_recall_stmt(
        cleaned_query,
        city=city,
        category=category,
        user_id=user_id,
        limit=limit,
    )
    async with session_scope() as db:
        rows = (await db.execute(stmt)).all()

    results: list[RetrievedChunk] = []
    for idx, row in enumerate(rows, start=1):
        results.append(
            RetrievedChunk(
                chunk_id=int(row.id),
                doc_id=str(row.doc_id),
                chunk_no=int(row.chunk_no),
                city=str(row.city),
                category=str(row.category),
                title=str(row.title),
                source_id=str(row.source_id),
                source_url=str(row.source_url),
                heading_path=str(row.heading_path),
                content=str(row.content),
                lexical_score=float(row.lex_score or 0.0),
                lexical_rank=idx,
            )
        )
    return results


async def recall_vector_chunks(
    query_embedding: Sequence[float],
    *,
    city: str = "",
    category: str = "",
    user_id: int | None = None,
    limit: int = DEFAULT_RECALL_TOP_K,
) -> list[RetrievedChunk]:
    """第二路召回：基于 pgvector HNSW 余弦距离 (<=>) 的稠密向量语义召回。"""
    if not query_embedding:
        return []

    stmt = build_vector_recall_stmt(
        query_embedding,
        city=city,
        category=category,
        user_id=user_id,
        limit=limit,
    )
    async with session_scope() as db:
        rows = (await db.execute(stmt)).all()

    results: list[RetrievedChunk] = []
    for idx, row in enumerate(rows, start=1):
        dist = float(row.cos_dist if row.cos_dist is not None else 1.0)
        sim = max(0.0, 1.0 - dist)
        results.append(
            RetrievedChunk(
                chunk_id=int(row.id),
                doc_id=str(row.doc_id),
                chunk_no=int(row.chunk_no),
                city=str(row.city),
                category=str(row.category),
                title=str(row.title),
                source_id=str(row.source_id),
                source_url=str(row.source_url),
                heading_path=str(row.heading_path),
                content=str(row.content),
                vector_score=sim,
                vector_rank=idx,
            )
        )
    return results


async def hybrid_retrieve_guides(
    query: str,
    *,
    city: str = "",
    category: str = "",
    top_k: int = DEFAULT_FINAL_TOP_K,
    recall_top_k: int = DEFAULT_RECALL_TOP_K,
    rerank_pool_size: int = DEFAULT_RERANK_POOL_SIZE,
    user_id: int | None = None,
    embedding_client: DashScopeEmbeddingClient | None = None,
    rerank_client: DashScopeRerankClient | None = None,
) -> list[RetrievedChunk]:
    """执行完整的双路召回 (pg_trgm + pgvector) -> RRF (k=60) 融合 -> 百炼 Rerank 精排流水线。"""
    cleaned_query = (query or "").strip()
    if not cleaned_query:
        return []

    safe_top_k = max(1, top_k)
    emb_client = embedding_client or DashScopeEmbeddingClient()
    rnk_client = rerank_client or DashScopeRerankClient()

    async def _safe_embed_query() -> list[float]:
        try:
            vectors = await emb_client.embed_texts([cleaned_query[:2000]])
            return vectors[0] if vectors else []
        except EmbeddingError as exc:
            logger.warning("RAG 查询向量生成失败，降级为仅使用 pg_trgm 字面召回: %s", exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("RAG 查询向量调用异常，降级为仅使用 pg_trgm 字面召回: %s", exc)
        return []

    # 1. 将百炼 Embedding HTTP 请求与 PostgreSQL 字面路查询并发执行（重叠网络 RTT 且不增加并发 DB 连接）
    query_vec, lexical_hits = await asyncio.gather(
        _safe_embed_query(),
        recall_lexical_chunks(
            cleaned_query,
            city=city,
            category=category,
            user_id=user_id,
            limit=recall_top_k,
        ),
    )

    # 2. 执行第二路向量召回
    vector_hits = (
        await recall_vector_chunks(
            query_vec,
            city=city,
            category=category,
            user_id=user_id,
            limit=recall_top_k,
        )
        if query_vec
        else []
    )

    if not lexical_hits and not vector_hits:
        return []

    # 3. RRF (k=60) 倒数秩融合
    rrf_candidates = rrf_fuse_candidates(
        lexical_hits,
        vector_hits,
        rrf_k=DEFAULT_RRF_K,
        max_candidates=max(safe_top_k, rerank_pool_size),
    )

    if len(rrf_candidates) <= 1:
        return rrf_candidates[:safe_top_k]

    # 4. 百炼 Cross-Encoder 精排（失败时无缝降级回 RRF 排序结果）
    docs_for_rerank = [
        f"【{c.city}·{c.category}】{c.title} | {c.heading_path}\n{c.content}"
        for c in rrf_candidates
    ]
    try:
        reranked_items = await rnk_client.rerank(
            query=cleaned_query,
            documents=docs_for_rerank,
            top_n=safe_top_k,
        )
        if reranked_items:
            final_chunks: list[RetrievedChunk] = []
            for r_item in reranked_items[:safe_top_k]:
                candidate = rrf_candidates[r_item.index]
                final_chunks.append(replace(candidate, rerank_score=r_item.relevance_score))
            return final_chunks
    except RerankError as exc:
        logger.warning("百炼 Rerank 调用失败，自动降级使用 RRF 融合排序结果: %s", exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("百炼 Rerank 异常，自动降级使用 RRF 融合排序结果: %s", exc)

    return rrf_candidates[:safe_top_k]
