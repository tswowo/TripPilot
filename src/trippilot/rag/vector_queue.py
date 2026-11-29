"""攻略向量化任务的 Redis Streams 队列。"""

from contextlib import suppress
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError

from trippilot.config import get_settings
from trippilot.db import guide_repo

_RELEASE_LOCK_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

_RENEW_LOCK_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
return 0
"""


class VectorQueueUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class VectorTask:
    task_id: str
    doc_id: str
    user_id: int
    mode: Literal["new", "resume"]


@dataclass(frozen=True)
class EnqueueDecision:
    accepted: bool
    task_id: str | None = None
    mode: Literal["new", "resume"] | None = None
    reason: str | None = None


def lock_key(doc_id: str) -> str:
    return f"trippilot:guide-vectorization:lock:{doc_id}"


async def ensure_consumer_group(redis: Redis) -> None:
    settings = get_settings()
    try:
        await redis.xgroup_create(
            settings.vector_queue_stream,
            settings.vector_queue_group,
            id="0-0",
            mkstream=True,
        )
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


async def enqueue_vectorization(
    redis: Redis,
    *,
    doc_id: str,
    user_id: int,
) -> EnqueueDecision:
    settings = get_settings()
    await guide_repo.recover_stale_vectorization(
        doc_id=doc_id,
        user_id=user_id,
        stale_seconds=settings.vector_task_stale_seconds,
    )
    guide = await guide_repo.get_user_guide(doc_id=doc_id, user_id=user_id)
    if guide is None:
        raise LookupError("文档不存在")
    if guide.vector_status == "completed":
        return EnqueueDecision(False, reason="文档已完成向量化")
    if guide.vector_status in {"queued", "processing"}:
        return EnqueueDecision(False, reason="文档已在队列中或正在向量化")
    if guide.vector_total_chunks == 0:
        raise ValueError("文档没有可向量化的内容")

    mode: Literal["new", "resume"] = (
        "new" if guide.vector_completed_chunks == 0 else "resume"
    )
    task_id = uuid4().hex
    key = lock_key(doc_id)
    try:
        await ensure_consumer_group(redis)
        acquired = await redis.set(
            key,
            task_id,
            nx=True,
            ex=settings.vector_task_lock_ttl_seconds,
        )
        if not acquired:
            return EnqueueDecision(False, reason="文档已有向量化任务")
        if not await guide_repo.mark_guide_queued(doc_id=doc_id, user_id=user_id):
            await release_task_lock(redis, doc_id=doc_id, task_id=task_id)
            return EnqueueDecision(False, reason="文档状态已变更，请刷新后重试")
        try:
            await redis.xadd(
                settings.vector_queue_stream,
                {
                    "task_id": task_id,
                    "doc_id": doc_id,
                    "user_id": user_id,
                    "mode": mode,
                },
            )
        except RedisError as exc:
            await release_task_lock(redis, doc_id=doc_id, task_id=task_id)
            await guide_repo.mark_guide_queue_failed(
                doc_id=doc_id,
                user_id=user_id,
                error_message="Redis 队列暂不可用",
            )
            raise VectorQueueUnavailable("Redis 队列暂不可用") from exc
    except RedisError as exc:
        with suppress(RedisError):
            await release_task_lock(redis, doc_id=doc_id, task_id=task_id)
        raise VectorQueueUnavailable("Redis 队列暂不可用") from exc

    return EnqueueDecision(True, task_id=task_id, mode=mode)


def parse_vector_task(fields: dict) -> VectorTask:
    mode = fields["mode"]
    if mode not in {"new", "resume"}:
        raise ValueError("无效的向量化任务类型")
    return VectorTask(
        task_id=fields["task_id"],
        doc_id=fields["doc_id"],
        user_id=int(fields["user_id"]),
        mode=mode,
    )


async def owns_task_lock(redis: Redis, task: VectorTask) -> bool:
    return await redis.get(lock_key(task.doc_id)) == task.task_id


async def release_task_lock(redis: Redis, *, doc_id: str, task_id: str) -> None:
    await redis.eval(_RELEASE_LOCK_SCRIPT, 1, lock_key(doc_id), task_id)


async def reclaim_task_lock(redis: Redis, task: VectorTask) -> bool:
    key = lock_key(task.doc_id)
    if await redis.exists(key):
        return False
    return bool(
        await redis.set(
            key,
            task.task_id,
            nx=True,
            ex=get_settings().vector_task_lock_ttl_seconds,
        )
    )


async def renew_task_lock(redis: Redis, task: VectorTask, ttl_seconds: int) -> bool:
    renewed = await redis.eval(
        _RENEW_LOCK_SCRIPT,
        1,
        lock_key(task.doc_id),
        task.task_id,
        ttl_seconds * 1000,
    )
    return bool(renewed)


async def acknowledge_task(redis: Redis, *, message_id: str, task: VectorTask) -> None:
    settings = get_settings()
    await release_task_lock(redis, doc_id=task.doc_id, task_id=task.task_id)
    await redis.xack(settings.vector_queue_stream, settings.vector_queue_group, message_id)
