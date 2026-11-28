import math

import httpx
import pytest

from trippilot.config import get_settings


@pytest.mark.asyncio
async def test_dashscope_embeds_hello_world():
    settings = get_settings()
    assert settings.dashscope_api_key, "DASHSCOPE_API_KEY 未设置，请检查 .env"

    async with httpx.AsyncClient(timeout=settings.request_timeout_s, trust_env=False) as client:
        response = await client.post(
            f"{settings.dashscope_base_url.rstrip('/')}/embeddings",
            headers={"Authorization": f"Bearer {settings.dashscope_api_key}"},
            json={"model": settings.embedding_model, "input": ["hello-world"]},
        )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert len(data) == 1

    vector = data[0]["embedding"]
    assert len(vector) == settings.embedding_dimensions
    assert all(isinstance(value, (int, float)) and math.isfinite(value) for value in vector)
    print(f"百炼 Embedding 连通性正常：model={settings.embedding_model}, dimensions={len(vector)}")
