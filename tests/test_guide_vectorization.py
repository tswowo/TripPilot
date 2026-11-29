"""手动向量化后台任务的纯 Mock 测试。"""

import asyncio
from types import SimpleNamespace

import pytest

from trippilot.rag import vectorization
from trippilot.rag.embeddings import EmbeddingError


def _settings():
    return SimpleNamespace(
        embedding_batch_size=1,
        embedding_model="test-model",
        embedding_dimensions=2,
    )


async def test_vectorization_processes_batches_and_marks_completed(monkeypatch):
    pending = [
        [SimpleNamespace(id=1, heading_path="北京 > 周游 > 公交", content="first")],
        [SimpleNamespace(id=2, heading_path="北京 > 观光 > 博物馆", content="second")],
        [],
    ]
    batches: list[list[str]] = []
    saved: list[dict] = []
    completed: list[str] = []

    async def claim(**kwargs):
        assert kwargs == {"doc_id": "doc-1", "user_id": 7}
        return 2

    async def get_pending(**kwargs):
        assert kwargs["limit"] == 1
        return pending.pop(0)

    class FakeClient:
        async def embed_texts(self, texts):
            batches.append(texts)
            return [[float(index), 1.0] for index in range(len(texts))]

    async def save_batch(**kwargs):
        saved.append(kwargs)
        return len(kwargs["chunk_ids"])

    async def mark_completed(**kwargs):
        completed.append(kwargs["doc_id"])
        return True

    monkeypatch.setattr(vectorization.guide_repo, "claim_guide_vectorization", claim)
    monkeypatch.setattr(vectorization.guide_repo, "get_pending_chunks", get_pending)
    monkeypatch.setattr(vectorization.guide_repo, "save_embedding_batch", save_batch)
    monkeypatch.setattr(vectorization.guide_repo, "mark_guide_completed", mark_completed)
    monkeypatch.setattr(vectorization, "DashScopeEmbeddingClient", FakeClient)
    monkeypatch.setattr(vectorization, "get_settings", _settings)

    await vectorization.vectorize_document(doc_id="doc-1", user_id=7)

    assert batches == [
        ["北京 > 周游 > 公交\nfirst"],
        ["北京 > 观光 > 博物馆\nsecond"],
    ]
    assert [item["chunk_ids"] for item in saved] == [[1], [2]]
    assert all(item["model"] == "test-model" for item in saved)
    assert completed == ["doc-1"]


async def test_vectorization_persists_safe_failure_message(monkeypatch):
    failures: list[dict] = []

    async def claim(**kwargs):
        return 1

    async def get_pending(**kwargs):
        return [SimpleNamespace(id=1, heading_path="北京 > 交通", content="first")]

    class FailingClient:
        async def embed_texts(self, texts):
            raise EmbeddingError("Embedding 服务暂时不可用（HTTP 429）")

    async def mark_failed(**kwargs):
        failures.append(kwargs)
        return True

    monkeypatch.setattr(vectorization.guide_repo, "claim_guide_vectorization", claim)
    monkeypatch.setattr(vectorization.guide_repo, "get_pending_chunks", get_pending)
    monkeypatch.setattr(vectorization.guide_repo, "mark_guide_failed", mark_failed)
    monkeypatch.setattr(vectorization, "DashScopeEmbeddingClient", FailingClient)
    monkeypatch.setattr(vectorization, "get_settings", _settings)

    await vectorization.vectorize_document(doc_id="doc-1", user_id=7)

    assert failures == [
        {
            "doc_id": "doc-1",
            "error_message": "Embedding 服务暂时不可用（HTTP 429）",
        }
    ]


async def test_vectorization_does_not_expose_unexpected_exception_details(monkeypatch):
    failures: list[dict] = []

    async def claim(**kwargs):
        return 1

    async def get_pending(**kwargs):
        raise RuntimeError("secret connection string")

    async def mark_failed(**kwargs):
        failures.append(kwargs)
        return True

    monkeypatch.setattr(vectorization.guide_repo, "claim_guide_vectorization", claim)
    monkeypatch.setattr(vectorization.guide_repo, "get_pending_chunks", get_pending)
    monkeypatch.setattr(vectorization.guide_repo, "mark_guide_failed", mark_failed)
    monkeypatch.setattr(vectorization, "get_settings", _settings)

    await vectorization.vectorize_document(doc_id="doc-1", user_id=7)

    assert failures[0]["error_message"] == "向量化失败（RuntimeError）"
    assert "secret" not in failures[0]["error_message"]


async def test_vectorization_marks_cancelled_task_as_failed(monkeypatch):
    failures: list[dict] = []

    async def claim(**kwargs):
        return 1

    async def get_pending(**kwargs):
        return [SimpleNamespace(id=1, heading_path="北京 > 交通", content="first")]

    class CancelledClient:
        async def embed_texts(self, texts):
            raise asyncio.CancelledError

    async def mark_failed(**kwargs):
        failures.append(kwargs)
        return True

    monkeypatch.setattr(vectorization.guide_repo, "claim_guide_vectorization", claim)
    monkeypatch.setattr(vectorization.guide_repo, "get_pending_chunks", get_pending)
    monkeypatch.setattr(vectorization.guide_repo, "mark_guide_failed", mark_failed)
    monkeypatch.setattr(vectorization, "DashScopeEmbeddingClient", CancelledClient)
    monkeypatch.setattr(vectorization, "get_settings", _settings)

    with pytest.raises(asyncio.CancelledError):
        await vectorization.vectorize_document(doc_id="doc-1", user_id=7)
    assert failures == [{"doc_id": "doc-1", "error_message": "向量化任务已取消"}]


async def test_vectorization_caps_batch_size_for_dashscope(monkeypatch):
    requested_limits: list[int] = []

    async def claim(**kwargs):
        return 0

    async def get_pending(*, doc_id: str, limit: int):
        requested_limits.append(limit)
        return []

    async def mark_completed(**kwargs):
        return True

    monkeypatch.setattr(vectorization.guide_repo, "claim_guide_vectorization", claim)
    monkeypatch.setattr(vectorization.guide_repo, "get_pending_chunks", get_pending)
    monkeypatch.setattr(vectorization.guide_repo, "mark_guide_completed", mark_completed)
    monkeypatch.setattr(
        vectorization,
        "get_settings",
        lambda: SimpleNamespace(
            embedding_batch_size=32,
            embedding_model="test-model",
            embedding_dimensions=2,
        ),
    )

    await vectorization.vectorize_document(doc_id="doc-1", user_id=7)

    assert requested_limits == [20]


async def test_vectorization_resumes_only_unembedded_chunks_after_partial_failure(monkeypatch):
    state = SimpleNamespace(
        vector_status="pending",
        vector_completed_chunks=0,
        vector_total_chunks=3,
    )
    chunks = [
        SimpleNamespace(id=1, heading_path="广州 > 交通", content="地铁", embedding=None),
        SimpleNamespace(id=2, heading_path="广州 > 美食", content="早茶", embedding=None),
        SimpleNamespace(id=3, heading_path="广州 > 景点", content="陈家祠", embedding=None),
    ]
    embedded_batches: list[list[str]] = []
    failures: list[dict] = []
    completed: list[str] = []

    async def claim(**kwargs):
        assert kwargs == {"doc_id": "doc-1", "user_id": 7}
        if state.vector_status not in {"pending", "failed"}:
            return None
        state.vector_status = "processing"
        return sum(chunk.embedding is None for chunk in chunks)

    async def get_pending(*, doc_id: str, limit: int):
        assert doc_id == "doc-1"
        return [chunk for chunk in chunks if chunk.embedding is None][:limit]

    class PartialFailureClient:
        def __init__(self):
            self.calls = 0

        async def embed_texts(self, texts):
            self.calls += 1
            embedded_batches.append(texts)
            if self.calls == 1:
                return [[1.0, 0.0] for _ in texts]
            if self.calls == 2:
                raise EmbeddingError("Embedding 服务暂时不可用（HTTP 429）")
            return [[0.0, 1.0] for _ in texts]

    async def save_batch(**kwargs):
        by_id = {chunk.id: chunk for chunk in chunks}
        saved = 0
        for chunk_id, embedding in zip(kwargs["chunk_ids"], kwargs["embeddings"], strict=True):
            chunk = by_id[chunk_id]
            if chunk.embedding is None:
                chunk.embedding = embedding
                saved += 1
        state.vector_completed_chunks += saved
        return saved

    async def mark_failed(**kwargs):
        failures.append(kwargs)
        state.vector_status = "failed"
        return True

    async def mark_completed(**kwargs):
        completed.append(kwargs["doc_id"])
        state.vector_status = "completed"
        state.vector_completed_chunks = state.vector_total_chunks
        return True

    monkeypatch.setattr(vectorization.guide_repo, "claim_guide_vectorization", claim)
    monkeypatch.setattr(vectorization.guide_repo, "get_pending_chunks", get_pending)
    monkeypatch.setattr(vectorization.guide_repo, "save_embedding_batch", save_batch)
    monkeypatch.setattr(vectorization.guide_repo, "mark_guide_failed", mark_failed)
    monkeypatch.setattr(vectorization.guide_repo, "mark_guide_completed", mark_completed)
    monkeypatch.setattr(vectorization, "DashScopeEmbeddingClient", PartialFailureClient)
    monkeypatch.setattr(
        vectorization,
        "get_settings",
        lambda: SimpleNamespace(
            embedding_batch_size=2,
            embedding_model="test-model",
            embedding_dimensions=2,
        ),
    )

    await vectorization.vectorize_document(doc_id="doc-1", user_id=7)

    assert state.vector_status == "failed"
    assert state.vector_completed_chunks == 2
    assert [chunk.embedding is not None for chunk in chunks] == [True, True, False]
    assert failures == [
        {"doc_id": "doc-1", "error_message": "Embedding 服务暂时不可用（HTTP 429）"}
    ]

    await vectorization.vectorize_document(doc_id="doc-1", user_id=7)

    assert embedded_batches == [
        ["广州 > 交通\n地铁", "广州 > 美食\n早茶"],
        ["广州 > 景点\n陈家祠"],
        ["广州 > 景点\n陈家祠"],
    ]
    assert all(chunk.embedding is not None for chunk in chunks)
    assert state.vector_status == "completed"
    assert state.vector_completed_chunks == 3
    assert completed == ["doc-1"]


async def test_vectorization_skips_document_not_claimed(monkeypatch):
    async def claim(**kwargs):
        return None

    class ForbiddenClient:
        def __init__(self):
            raise AssertionError("未领取任务不得创建 Embedding 客户端")

    monkeypatch.setattr(vectorization.guide_repo, "claim_guide_vectorization", claim)
    monkeypatch.setattr(vectorization, "DashScopeEmbeddingClient", ForbiddenClient)

    await vectorization.vectorize_document(doc_id="doc-1", user_id=7)
