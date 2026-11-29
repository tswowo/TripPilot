"""运行期配置：只从环境变量 / .env 读取，代码里不出现任何明文密钥。"""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-flash"
    dashscope_api_key: str = ""
    dashscope_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    embedding_model: str = "text-embedding-v3"
    embedding_dimensions: int = Field(default=1024, ge=1024, le=1024)
    embedding_batch_size: int = Field(default=20, ge=1, le=128)
    embedding_max_retries: int = Field(default=3, ge=0, le=10)
    guide_upload_max_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    redis_url: str = "redis://127.0.0.1:6379/0"
    vector_queue_stream: str = "trippilot:guide-vectorization"
    vector_queue_group: str = "trippilot-guide-workers"
    vector_worker_concurrency: int = Field(default=2, ge=1, le=16)
    vector_task_lock_ttl_seconds: int = Field(default=300, ge=30)
    vector_task_reclaim_idle_ms: int = Field(default=180_000, ge=1_000)
    vector_task_stale_seconds: int = Field(default=900, ge=60)
    rerank_model: str = "gte-rerank"

    amap_maps_api_key: str = ""
    meituan_ht_token: str = ""
    meituan_raw_json: bool = True
    # pg
    postgres_uri: str = ""

    amap_mcp_base_url: str = "https://mcp.amap.com/mcp"
    request_timeout_s: float = 60.0
    # JWT
    secret_key: str = ""
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 30


@lru_cache
def get_settings() -> Settings:
    return Settings()
