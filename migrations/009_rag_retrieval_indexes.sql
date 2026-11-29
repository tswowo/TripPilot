-- 009_rag_retrieval_indexes.sql
-- 为旅行攻略切片表 (trippilot_guide_chunks) 补齐双路混合召回所需的索引：
-- 1. pgvector HNSW 余弦距离索引（加速 ORDER BY embedding <=> query_vec 稠密向量语义召回）
-- 2. pg_trgm 单列 GIN 索引（分别覆盖 heading_path 与 content，支持 PostgreSQL BitmapOr 索引扫描匹配 <% 与 ILIKE）

CREATE INDEX IF NOT EXISTS idx_trippilot_guide_chunks_embedding_hnsw
    ON trippilot_guide_chunks
    USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

CREATE INDEX IF NOT EXISTS idx_trippilot_guide_chunks_heading_trgm
    ON trippilot_guide_chunks
    USING gin (heading_path gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_trippilot_guide_chunks_content_trgm
    ON trippilot_guide_chunks
    USING gin (content gin_trgm_ops);
