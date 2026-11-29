import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from trippilot.api.auth import router as auth_router
from trippilot.api.chat import router as chat_router
from trippilot.api.conversations import router as conversations_router
from trippilot.api.guides import GuideUploadSizeLimitMiddleware
from trippilot.api.guides import router as guides_router
from trippilot.config import get_settings
from trippilot.db.session import dispose_engine
from trippilot.graph.builder import build_graph
from trippilot.graph.llm import build_summarizer_model
from trippilot.memory.service import shutdown_memory_tasks
from trippilot.tools import load_runtime_tools
from trippilot.worker import run_worker

logger = logging.getLogger(__name__)


def _log_worker_failure(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("向量化 Worker 已退出", exc_info=(type(exc), exc, exc.__traceback__))


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    if not settings.secret_key:
        raise RuntimeError("缺少 SECRET_KEY，无法签发 JWT")

    tools = await load_runtime_tools(settings)

    try:
        async with AsyncPostgresSaver.from_conn_string(settings.postgres_uri) as saver:
            await saver.setup()
            app.state.memory_extractor = build_summarizer_model(settings)
            app.state.graph = build_graph(saver, tools=tools)
            worker_task = asyncio.create_task(
                run_worker(install_signal_handlers=False),
                name="guide-vectorization-worker",
            )
            worker_task.add_done_callback(_log_worker_failure)
            try:
                yield
            finally:
                worker_task.cancel()
                await asyncio.gather(worker_task, return_exceptions=True)
                await shutdown_memory_tasks()
    finally:
        await dispose_engine()


app = FastAPI(lifespan=lifespan)
app.add_middleware(GuideUploadSizeLimitMiddleware)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


app.include_router(auth_router)
app.include_router(conversations_router)
app.include_router(guides_router)
app.include_router(chat_router)
