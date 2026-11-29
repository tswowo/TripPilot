"""Redis Streams 防重与 Worker 消费的隔离测试。"""

from types import SimpleNamespace

import pytest
from fakeredis.aioredis import FakeRedis
from redis.exceptions import RedisError

from trippilot import worker
from trippilot.rag import vector_queue


@pytest.fixture
async def redis_client():
    client = FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


@pytest.fixture
def settings(monkeypatch):
    value = SimpleNamespace(
        redis_url="redis://localhost/0",
        vector_queue_stream="trippilot:test-vectorization",
        vector_queue_group="test-workers",
        vector_worker_concurrency=2,
        vector_task_lock_ttl_seconds=120,
        vector_task_reclaim_idle_ms=1000,
        vector_task_stale_seconds=300,
    )
    monkeypatch.setattr(vector_queue, "get_settings", lambda: value)
    monkeypatch.setattr(worker, "get_settings", lambda: value)
    return value


@pytest.fixture
def guide_state():
    return SimpleNamespace(
        exists=True,
        vector_status="pending",
        vector_total_chunks=3,
        vector_completed_chunks=0,
        queued=[],
        queue_failed=[],
        queue_update_accepted=True,
        recovered=[],
        stale=False,
    )


@pytest.fixture
def guide_repo(monkeypatch, guide_state):
    async def recover_stale_vectorization(**kwargs):
        guide_state.recovered.append(kwargs)
        if (
            guide_state.vector_status == "processing"
            and guide_state.stale
            and kwargs["stale_seconds"] == 300
        ):
            guide_state.vector_status = "failed"
            return True
        return False

    async def get_user_guide(**kwargs):
        assert kwargs == {"doc_id": "doc-1", "user_id": 7}
        return SimpleNamespace(**vars(guide_state)) if guide_state.exists else None

    async def mark_guide_queued(**kwargs):
        if not guide_state.queue_update_accepted:
            return False
        guide_state.queued.append(kwargs)
        guide_state.vector_status = "queued"
        return True

    async def mark_guide_queue_failed(**kwargs):
        guide_state.queue_failed.append(kwargs)
        guide_state.vector_status = "failed"
        return True

    async def mark_guide_failed(**kwargs):
        guide_state.vector_status = "failed"
        return True

    monkeypatch.setattr(vector_queue.guide_repo, "recover_stale_vectorization", recover_stale_vectorization)
    monkeypatch.setattr(vector_queue.guide_repo, "get_user_guide", get_user_guide)
    monkeypatch.setattr(vector_queue.guide_repo, "mark_guide_queued", mark_guide_queued)
    monkeypatch.setattr(
        vector_queue.guide_repo, "mark_guide_queue_failed", mark_guide_queue_failed
    )
    monkeypatch.setattr(worker.guide_repo, "recover_stale_vectorization", recover_stale_vectorization)
    monkeypatch.setattr(worker.guide_repo, "mark_guide_failed", mark_guide_failed)
    return guide_state


async def _enqueue(redis_client):
    return await vector_queue.enqueue_vectorization(redis_client, doc_id="doc-1", user_id=7)


async def test_new_task_is_persisted_and_duplicate_is_rejected(
    redis_client, settings, guide_repo
):
    first = await _enqueue(redis_client)
    second = await _enqueue(redis_client)

    assert first.accepted is True
    assert first.mode == "new"
    assert second.accepted is False
    assert "已在队列" in second.reason
    assert await redis_client.xlen(settings.vector_queue_stream) == 1
    assert await redis_client.exists(vector_queue.lock_key("doc-1"))
    assert guide_repo.queued == [{"doc_id": "doc-1", "user_id": 7}]


async def test_partial_document_is_enqueued_as_resume(redis_client, settings, guide_repo):
    guide_repo.vector_status = "failed"
    guide_repo.vector_completed_chunks = 2

    decision = await _enqueue(redis_client)

    assert decision.accepted is True
    assert decision.mode == "resume"
    messages = await redis_client.xrange(settings.vector_queue_stream)
    assert messages[0][1]["mode"] == "resume"


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("completed", "已完成"),
        ("queued", "已在队列"),
        ("processing", "正在向量化"),
    ],
)
async def test_inactive_statuses_do_not_enqueue(
    redis_client, settings, guide_repo, status, reason
):
    guide_repo.vector_status = status

    decision = await _enqueue(redis_client)

    assert decision.accepted is False
    assert reason in decision.reason
    assert await redis_client.xlen(settings.vector_queue_stream) == 0


async def test_redis_failure_rolls_back_queued_status(
    redis_client, settings, guide_repo, monkeypatch
):
    async def fail_xadd(*args, **kwargs):
        raise RedisError("connection lost")

    monkeypatch.setattr(redis_client, "xadd", fail_xadd)

    with pytest.raises(vector_queue.VectorQueueUnavailable):
        await _enqueue(redis_client)

    assert guide_repo.queued == [{"doc_id": "doc-1", "user_id": 7}]
    assert guide_repo.queue_failed == [
        {"doc_id": "doc-1", "user_id": 7, "error_message": "Redis 队列暂不可用"}
    ]
    assert guide_repo.vector_status == "failed"
    assert not await redis_client.exists(vector_queue.lock_key("doc-1"))
    assert await redis_client.xlen(settings.vector_queue_stream) == 0


async def test_deleted_document_is_not_enqueued(redis_client, settings, guide_repo):
    guide_repo.queue_update_accepted = False

    decision = await _enqueue(redis_client)

    assert decision.accepted is False
    assert "状态已变更" in decision.reason
    assert await redis_client.xlen(settings.vector_queue_stream) == 0
    assert not await redis_client.exists(vector_queue.lock_key("doc-1"))


async def test_existing_lock_prevents_duplicate_stream_entry(
    redis_client, settings, guide_repo
):
    await redis_client.set(vector_queue.lock_key("doc-1"), "another-task", ex=120)

    decision = await _enqueue(redis_client)

    assert decision.accepted is False
    assert await redis_client.xlen(settings.vector_queue_stream) == 0


async def test_worker_acknowledges_and_skips_duplicate_delivery(
    redis_client, settings, guide_repo, monkeypatch
):
    await _enqueue(redis_client)
    message_id, fields = (await redis_client.xrange(settings.vector_queue_stream))[0]
    calls = []

    async def vectorize(**kwargs):
        calls.append(kwargs)
        guide_repo.vector_status = "completed"
        return True

    monkeypatch.setattr(worker, "vectorize_document", vectorize)
    await redis_client.xreadgroup(
        settings.vector_queue_group,
        "consumer-1",
        {settings.vector_queue_stream: ">"},
    )

    await worker.process_message(redis_client, message_id=message_id, fields=fields)
    await worker.process_message(redis_client, message_id=message_id, fields=fields)

    assert calls == [{"doc_id": "doc-1", "user_id": 7}]
    assert not await redis_client.exists(vector_queue.lock_key("doc-1"))
    pending_summary = await redis_client.xpending(
        settings.vector_queue_stream, settings.vector_queue_group
    )
    assert pending_summary["pending"] == 0


async def test_worker_reclaims_valid_task_after_queue_lock_expires(
    redis_client, settings, guide_repo, monkeypatch
):
    await _enqueue(redis_client)
    message_id, fields = (await redis_client.xrange(settings.vector_queue_stream))[0]
    await redis_client.delete(vector_queue.lock_key("doc-1"))
    calls = []

    async def vectorize(**kwargs):
        calls.append(kwargs)
        guide_repo.vector_status = "completed"
        return True

    monkeypatch.setattr(worker, "vectorize_document", vectorize)
    await worker.process_message(redis_client, message_id=message_id, fields=fields)

    assert calls == [{"doc_id": "doc-1", "user_id": 7}]
    pending_summary = await redis_client.xpending(
        settings.vector_queue_stream, settings.vector_queue_group
    )
    assert pending_summary["pending"] == 0


async def test_reclaimed_processing_task_waits_until_stale_before_retry(
    redis_client, settings, guide_repo, monkeypatch
):
    await _enqueue(redis_client)
    message_id, fields = (await redis_client.xrange(settings.vector_queue_stream))[0]
    guide_repo.vector_status = "processing"
    await redis_client.delete(vector_queue.lock_key("doc-1"))
    await redis_client.xreadgroup(
        settings.vector_queue_group,
        "consumer-1",
        {settings.vector_queue_stream: ">"},
    )
    calls = []

    async def vectorize(**kwargs):
        if guide_repo.vector_status == "processing":
            return False
        calls.append(kwargs)
        guide_repo.vector_status = "completed"
        return True

    monkeypatch.setattr(worker, "vectorize_document", vectorize)
    await worker.process_message(
        redis_client, message_id=message_id, fields=fields, reclaimed=True
    )

    pending = await redis_client.xpending_range(
        settings.vector_queue_stream, settings.vector_queue_group, "-", "+", 10
    )
    assert [item["message_id"] for item in pending] == [message_id]
    assert calls == []
    assert not await redis_client.exists(vector_queue.lock_key("doc-1"))

    guide_repo.stale = True
    await worker.process_message(
        redis_client, message_id=message_id, fields=fields, reclaimed=True
    )

    assert calls == [{"doc_id": "doc-1", "user_id": 7}]
    pending_summary = await redis_client.xpending(
        settings.vector_queue_stream, settings.vector_queue_group
    )
    assert pending_summary["pending"] == 0


async def test_reclaimed_message_waits_while_original_lock_is_alive(
    redis_client, settings, guide_repo, monkeypatch
):
    await _enqueue(redis_client)
    message_id, fields = (await redis_client.xrange(settings.vector_queue_stream))[0]
    await redis_client.xreadgroup(
        settings.vector_queue_group,
        "consumer-1",
        {settings.vector_queue_stream: ">"},
    )

    async def forbidden_vectorize(**kwargs):
        raise AssertionError("原任务锁仍有效时不得重复执行")

    monkeypatch.setattr(worker, "vectorize_document", forbidden_vectorize)
    await worker.process_message(
        redis_client, message_id=message_id, fields=fields, reclaimed=True
    )

    pending = await redis_client.xpending_range(
        settings.vector_queue_stream, settings.vector_queue_group, "-", "+", 10
    )
    assert [item["message_id"] for item in pending] == [message_id]


async def test_worker_failure_marks_failed_and_acknowledges(
    redis_client, settings, guide_repo, monkeypatch
):
    await _enqueue(redis_client)
    message_id, fields = (await redis_client.xrange(settings.vector_queue_stream))[0]

    async def fail_vectorize(**kwargs):
        raise RuntimeError("database failed")

    monkeypatch.setattr(worker, "vectorize_document", fail_vectorize)
    await worker.process_message(redis_client, message_id=message_id, fields=fields)

    assert guide_repo.vector_status == "failed"
    pending_summary = await redis_client.xpending(
        settings.vector_queue_stream, settings.vector_queue_group
    )
    assert pending_summary["pending"] == 0
