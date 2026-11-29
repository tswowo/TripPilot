"""攻略向量化 Worker：可由 FastAPI 生命周期或 python -m trippilot.worker 启动。"""

import asyncio
import logging
import os
import signal
import time
from contextlib import suppress
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import RedisError

from trippilot.config import get_settings
from trippilot.db import guide_repo
from trippilot.db.session import dispose_engine
from trippilot.rag.vector_queue import (
    VectorTask,
    acknowledge_task,
    ensure_consumer_group,
    owns_task_lock,
    parse_vector_task,
    reclaim_task_lock,
    release_task_lock,
    renew_task_lock,
)
from trippilot.rag.vectorization import vectorize_document

logger = logging.getLogger(__name__)


async def _keep_lock_alive(redis: Redis, task: VectorTask, stop: asyncio.Event) -> None:
    interval = max(get_settings().vector_task_lock_ttl_seconds / 3, 1)
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            return
        except TimeoutError:
            if not await renew_task_lock(
                redis,
                task,
                get_settings().vector_task_lock_ttl_seconds,
            ):
                logger.warning("Vector task lock lost doc_id=%s", task.doc_id)
                return


async def process_message(
    redis: Redis,
    *,
    message_id: str,
    fields: dict,
    reclaimed: bool = False,
) -> None:
    settings = get_settings()
    try:
        task = parse_vector_task(fields)
    except (KeyError, TypeError, ValueError):
        logger.error("Discarding malformed vector task message_id=%s", message_id)
        await redis.xack(settings.vector_queue_stream, settings.vector_queue_group, message_id)
        return

    if reclaimed:
        if not await reclaim_task_lock(redis, task):
            return
        guide = await guide_repo.get_user_guide(doc_id=task.doc_id, user_id=task.user_id)
        if guide is None or guide.vector_status == "completed":
            await acknowledge_task(redis, message_id=message_id, task=task)
            return
    elif not await owns_task_lock(redis, task):
        guide = await guide_repo.get_user_guide(doc_id=task.doc_id, user_id=task.user_id)
        if guide is None or guide.vector_status not in {
            "pending",
            "queued",
            "processing",
            "failed",
        }:
            await redis.xack(
                settings.vector_queue_stream, settings.vector_queue_group, message_id
            )
            return
        if not await reclaim_task_lock(redis, task):
            await redis.xack(
                settings.vector_queue_stream, settings.vector_queue_group, message_id
            )
            return

    stop_heartbeat = asyncio.Event()
    heartbeat = asyncio.create_task(_keep_lock_alive(redis, task, stop_heartbeat))
    try:
        await guide_repo.recover_stale_vectorization(
            doc_id=task.doc_id,
            user_id=task.user_id,
            stale_seconds=settings.vector_task_stale_seconds,
        )
        logger.info(
            "Processing guide vectorization doc_id=%s mode=%s task_id=%s",
            task.doc_id,
            task.mode,
            task.task_id,
        )
        claimed = await vectorize_document(doc_id=task.doc_id, user_id=task.user_id)
        if not claimed:
            logger.info("Vector task not claimed yet doc_id=%s", task.doc_id)
            await release_task_lock(redis, doc_id=task.doc_id, task_id=task.task_id)
            return
    except asyncio.CancelledError:
        await release_task_lock(redis, doc_id=task.doc_id, task_id=task.task_id)
        raise
    except Exception:
        logger.exception("Guide vectorization worker failed doc_id=%s", task.doc_id)
        await guide_repo.mark_guide_failed(doc_id=task.doc_id, error_message="向量化 Worker 异常")
        await acknowledge_task(redis, message_id=message_id, task=task)
    else:
        await acknowledge_task(redis, message_id=message_id, task=task)
        logger.info("Finished guide vectorization doc_id=%s", task.doc_id)
    finally:
        stop_heartbeat.set()
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat


async def _reclaim_messages(redis: Redis, consumer: str) -> list[tuple[str, dict]]:
    settings = get_settings()
    result = await redis.xautoclaim(
        settings.vector_queue_stream,
        settings.vector_queue_group,
        consumer,
        min_idle_time=settings.vector_task_reclaim_idle_ms,
        start_id="0-0",
        count=100,
    )
    return [(message_id, fields) for message_id, fields in result[1]]


async def run_worker(*, install_signal_handlers: bool = True) -> None:
    settings = get_settings()
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    consumer = f"trippilot-worker-{uuid4().hex}"
    running: set[asyncio.Task] = set()
    stop = asyncio.Event()
    if install_signal_handlers:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop.set)

    try:
        await ensure_consumer_group(redis)
        logger.info("Vectorization worker started consumer=%s", consumer)
        last_reclaim = 0.0
        reclaim_interval = max(settings.vector_task_reclaim_idle_ms / 3000, 5)

        while not stop.is_set():
            running = {task for task in running if not task.done()}
            capacity = settings.vector_worker_concurrency - len(running)
            if capacity <= 0:
                await asyncio.wait(running, timeout=1, return_when=asyncio.FIRST_COMPLETED)
                continue

            now = time.monotonic()
            if now - last_reclaim >= reclaim_interval:
                messages = await _reclaim_messages(redis, consumer)
                for message_id, fields in messages[:capacity]:
                    running.add(
                        asyncio.create_task(
                            process_message(
                                redis,
                                message_id=message_id,
                                fields=fields,
                                reclaimed=True,
                            )
                        )
                    )
                last_reclaim = now
                capacity = settings.vector_worker_concurrency - len(running)
                if capacity <= 0:
                    continue

            try:
                response = await redis.xreadgroup(
                    settings.vector_queue_group,
                    consumer,
                    {settings.vector_queue_stream: ">"},
                    count=capacity,
                    block=1000,
                )
            except RedisError:
                logger.exception("Redis Streams read failed")
                await asyncio.sleep(1)
                continue

            for _, messages in response:
                for message_id, fields in messages:
                    running.add(
                        asyncio.create_task(
                            process_message(redis, message_id=message_id, fields=fields)
                        )
                    )
    finally:
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)
        await redis.aclose()


async def _run_cli() -> None:
    try:
        await run_worker()
    finally:
        await dispose_engine()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    loop_factory = asyncio.SelectorEventLoop if os.name == "nt" else None
    asyncio.run(_run_cli(), loop_factory=loop_factory)


if __name__ == "__main__":
    main()
