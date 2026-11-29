-- 008_rag_retrieval_indexes.sql
-- 为旅行攻略切片表 (trippilot_guide_chunks) 补齐双路混合召回所需的索引：
-- 1. pgvector HNSW 余弦距离索引（加速 embedding <=> query_vec 稠密向量语义召回）
-- 2. pg_trgm GIN 索引（加速 heading_path + content 的 word_similarity 与 ILIKE 字面关键词召回）

CREATE INDEX IF NOT EXISTS idx_trippilot_guide_chunks_embedding_hnsw
    ON trippilot_guide_chunks
    USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

CREATE INDEX IF NOT EXISTS idx_trippilot_guide_chunks_text_trgm
    ON trippilot_guide_chunks
    USING gin ((heading_path || ' ' || content) gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_trippilot_guide_chunks_doc_id
    ON trippilot_guide_chunks (doc_id);
