-- Phase 7: Enable pgvector extension and 384-dim HNSW cosine index for hybrid RRF retrieval

CREATE EXTENSION IF NOT EXISTS vector;

ALTER TABLE passages
    ADD COLUMN IF NOT EXISTS embedding vector(384);

CREATE INDEX IF NOT EXISTS idx_passages_embedding_hnsw
    ON passages USING hnsw (embedding vector_cosine_ops);
