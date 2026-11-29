"""PostgreSQL 双路混合召回（pg_trgm 字面 + pgvector 语义）、RRF 倒数秩融合与百炼 gte-rerank 精排引擎。

检索流水线（4 步）：
1. 【结构化元数据预过滤（Pre-filter）】：
   - 仅检索已完成向量化（`vector_status = 'completed'` 且 `embedding IS NOT NULL`）的攻略文档；
   - 按目的地城市 `city`（自动兼容 '南京' / '南京市' 归一化）与可选 `category` 精确过滤；
2. 【双路并发/独立召回】：
   - 第一路（字面关键词路 Lexical Recall，Top-20）：基于 `pg_trgm` 的 `word_similarity(query, heading_path || ' ' || content)`
     叠加分词 `ILIKE` 标题/正文匹配（解决 2 字短词如 '南博'、'科巷' 的 3-gram 滑窗盲区）；
   - 第二路（稠密向量路 Dense Vector Recall，Top-20）：调用百炼 `text-embedding-v3` 生成 1024 维查询向量，
     通过 `pgvector` 余弦距离 `embedding <=> query_vec` 检索语义相近切片；
3. 【RRF 倒数秩融合（Reciprocal Rank Fusion, k=60）】：
   - 按 `chunk_id` 去重合并两路排名：RRF_Score(c) = sum(1 / (60 + rank_i))，选出 RRF Top-15；
4. 【百炼 gte-rerank Cross-Encoder 精排】：
   - 对 RRF Top-15 执行交叉编码重打分，截取 Top-K（默认 Top-5）；
   - 若 Rerank 服务超时或不可用，0 中断无缝降级为直接返回 RRF Top-K。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from sqlalchemy import Float, cast, func, literal, or_, select

from trippilot.db.models import Guide, GuideChunk
from trippilot.db.session import session_scope
from trippilot.rag.embeddings import DashScopeEmbeddingClient, EmbeddingError
from trippilot.rag.rerank import DashScopeRerankClient, RerankError

logger = logging.getLogger(__name__)

DEFAULT_RECALL_TOP_K = 20
DEFAULT_RRF_K = 60
DEFAULT_RERANK_POOL_SIZE = 15
DEFAULT_FINAL_TOP_K = 5

_TOKEN_SPLIT_RE = re.compile(r"[\s,，。!！?？、;；:：/\\|()（）\[\]【】\"']+|\b")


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
    """将城市名归一化为常见变体集合（如 '南京' -> ('南京', '南京市')），防止入库与查询后缀不一致漏召回。"""
    cleaned = (city or "").strip()
    if not cleaned:
        return ()
    base = cleaned[:-1] if cleaned.endswith(("市", "州", "县", "区")) and len(cleaned) > 2 else cleaned
    variants = {cleaned, base, f"{base}市"}
    return tuple(sorted(v for v in variants if v))


def extract_query_keywords(query: str, *, max_tokens: int = 6) -> list[str]:
    """从查询串中提取去重保序的非空关键词 Token（用于补充 pg_trgm 对 2 字短词的 ILIKE 匹配）。"""
    raw_tokens = [t.strip() for t in _TOKEN_SPLIT_RE.split((query or "").strip()) if t.strip()]
    tokens: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        if len(tok) >= 2 and tok not in seen:
            seen.add(tok)
            tokens.append(tok)
            if len(tokens) >= max_tokens:
                break
    if not tokens and (query or "").strip():
        tokens.append((query or "").strip()[:32])
    return tokens


def rrf_fuse_candidates(
    lexical_hits: Sequence[RetrievedChunk],
    vector_hits: Sequence[RetrievedChunk],
    *,
    rrf_k: int = DEFAULT_RRF_K,
    max_candidates: int = DEFAULT_RERANK_POOL_SIZE,
) -> list[RetrievedChunk]:
    """使用倒数秩融合（RRF, k=60）合并字面路与向量路召回结果。

    公式：score(c) = (1 / (k + rank_lex)) + (1 / (k + rank_vec))
    其中 rank_lex 和 rank_vec 为从 1 开始的名次（未命中该路则对应项为 0）。
    """
    merged_by_id: dict[int, RetrievedChunk] = {}
    rrf_scores: dict[int, float] = {}

    for rank_idx, item in enumerate(lexical_hits, start=1):
        cid = item.chunk_id
        rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (1.0 / (rrf_k + rank_idx))
        merged_by_id[cid] = replace(
            item,
            lexical_rank=rank_idx,
            rrf_score=rrf_scores[cid],
        )

    for rank_idx, item in enumerate(vector_hits, start=1):
        cid = item.chunk_id
        rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (1.0 / (rrf_k + rank_idx))
        if cid in merged_by_id:
            existing = merged_by_id[cid]
            merged_by_id[cid] = replace(
                existing,
                vector_score=max(existing.vector_score, item.vector_score),
                vector_rank=rank_idx,
                rrf_score=rrf_scores[cid],
            )
        else:
            merged_by_id[cid] = replace(
                item,
                vector_rank=rank_idx,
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
) -> list:
    """构建结构化元数据预过滤（Pre-filter）WHERE 条件列表。"""
    conditions = [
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


async def recall_lexical_chunks(
    query: str,
    *,
    city: str = "",
    category: str = "",
    user_id: int | None = None,
    limit: int = DEFAULT_RECALL_TOP_K,
) -> list[RetrievedChunk]:
    """第一路召回：基于 pg_trgm word_similarity 与关键词 ILIKE 权重的字面匹配召回。"""
    cleaned_query = (query or "").strip()
    if not cleaned_query:
        return []

    conditions = _build_base_filter_conditions(city=city, category=category, user_id=user_id)
    combined_text = GuideChunk.heading_path + literal(" ") + GuideChunk.content
    trgm_sim = cast(func.word_similarity(cleaned_query, combined_text), Float)

    keywords = extract_query_keywords(cleaned_query)
    ilike_clauses = []
    for kw in keywords:
        escaped = kw.replace("%", r"\%").replace("_", r"\_")
        pattern = f"%{escaped}%"
        ilike_clauses.append(GuideChunk.heading_path.ilike(pattern))
        ilike_clauses.append(GuideChunk.content.ilike(pattern))

    match_filter = or_(trgm_sim > 0.05, *ilike_clauses) if ilike_clauses else (trgm_sim > 0.05)

    stmt = (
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
            trgm_sim.label("lex_score"),
        )
        .join(Guide, Guide.doc_id == GuideChunk.doc_id)
        .where(*conditions, match_filter)
        .order_by(trgm_sim.desc(), GuideChunk.id.asc())
        .limit(limit)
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
    """第二路召回：基于 pgvector 余弦距离 (<=>) 的稠密向量语义召回。"""
    if not query_embedding:
        return []

    conditions = _build_base_filter_conditions(city=city, category=category, user_id=user_id)
    cosine_dist = cast(GuideChunk.embedding.cosine_distance(list(query_embedding)), Float)

    stmt = (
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
        .order_by(cosine_dist.asc(), GuideChunk.id.asc())
        .limit(limit)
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
    """执行完整的双路召回 (pg_trgm + pgvector) -> RRF (k=60) 融合 -> 百炼 gte-rerank 精排流水线。"""
    cleaned_query = (query or "").strip()
    if not cleaned_query:
        return []

    emb_client = embedding_client or DashScopeEmbeddingClient()
    rnk_client = rerank_client or DashScopeRerankClient()

    # 1. 获取查询向量（若 Embedding 服务异常，降级为仅使用第一路 pg_trgm 字面召回）
    query_vec: list[float] = []
    try:
        vectors = await emb_client.embed_texts([cleaned_query])
        if vectors:
            query_vec = vectors[0]
    except EmbeddingError as exc:
        logger.warning("RAG 查询向量生成失败，降级为仅使用 pg_trgm 字面召回: %s", exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("RAG 查询向量调用异常，降级为仅使用 pg_trgm 字面召回: %s", exc)

    # 2. 执行双路召回
    lexical_hits = await recall_lexical_chunks(
        cleaned_query,
        city=city,
        category=category,
        user_id=user_id,
        limit=recall_top_k,
    )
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
        max_candidates=max(top_k, rerank_pool_size),
    )

    # 若候选数 <= 1，无需调用远程 Rerank
    if len(rrf_candidates) <= 1:
        return rrf_candidates[:top_k]

    # 4. 百炼 gte-rerank Cross-Encoder 精排（失败时无缝降级回 RRF 排序结果）
    docs_for_rerank = [
        f"【{c.city}·{c.category}】{c.title} | {c.heading_path}\n{c.content}"
        for c in rrf_candidates
    ]
    try:
        reranked_items = await rnk_client.rerank(
            query=cleaned_query,
            documents=docs_for_rerank,
            top_n=top_k,
        )
        if reranked_items:
            final_chunks: list[RetrievedChunk] = []
            for r_item in reranked_items[:top_k]:
                candidate = rrf_candidates[r_item.index]
                final_chunks.append(replace(candidate, rerank_score=r_item.relevance_score))
            return final_chunks
    except RerankError as exc:
        logger.warning("百炼 gte-rerank 调用失败，自动降级使用 RRF 融合排序结果: %s", exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("百炼 gte-rerank 异常，自动降级使用 RRF 融合排序结果: %s", exc)

    return rrf_candidates[:top_k]
