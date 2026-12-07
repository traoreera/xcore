"""
redis.py — Backend cache Redis pour CacheService.
"""

from __future__ import annotations

import json
from typing import Any

from ....kernel.observability import get_logger

logger = get_logger("xcore.services.cache.redis")


class RedisCacheBackend:
    """
    Backend cache Redis.
    JSON serialization for all python type support.

    Usage:
        ```python
        backend = RedisCacheBackend(url="redis://localhost:6379", ttl=300)
        await backend.connect()
        await backend.set("key", {"data": 1})
        value = await backend.get("key")
        ```
    """

    def __init__(self, url: str, ttl: int = 300) -> None:
        self._url = url
        self._ttl = ttl
        self._client = None

    async def connect(self) -> None:
        try:
            import redis.asyncio as aioredis
        except ImportError as e:
            raise ImportError("redis non installé — pip install redis[asyncio]") from e
        self._client = aioredis.from_url(self._url, decode_responses=True)
        await self._client.ping()

    async def disconnect(self) -> None:
        if self._client:
            await self._client.aclose()

    async def get(self, key: str) -> Any | None:
        raw = await self._client.get(key)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        ex = ttl if ttl is not None else self._ttl
        raw = json.dumps(value) if not isinstance(value, (str, bytes)) else value
        await self._client.set(key, raw, ex=ex if ex > 0 else None)

    async def mget(self, keys: list[str]) -> dict[str, Any]:
        """Récupère plusieurs clés via MGET."""
        if not keys:
            return {}
        raw_values = await self._client.mget(keys)
        results = {}
        for key, raw in zip(keys, raw_values):
            if raw is None:
                results[key] = None
                continue
            try:
                results[key] = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                results[key] = raw
        return results

    async def mset(self, mapping: dict[str, Any], ttl: int | None = None) -> None:
        """Définit plusieurs clés via Pipeline (pour supporter les TTL)."""
        if not mapping:
            return
        ex = ttl if ttl is not None else self._ttl
        async with self._client.pipeline() as pipe:
            for key, value in mapping.items():
                raw = (
                    json.dumps(value) if not isinstance(value, (str, bytes)) else value
                )
                pipe.set(key, raw, ex=ex if ex > 0 else None)
            await pipe.execute()

    async def delete(self, key: str) -> bool:
        return bool(await self._client.delete(key))

    async def exists(self, key: str) -> bool:
        return bool(await self._client.exists(key))

    async def clear(self, pattern: str | None = None) -> None:
        """Supprime les clés correspondant au pattern au lieu de flushdb()."""
        if pattern is None:
            pattern = "*"
        cursor = 0
        while True:
            cursor, keys = await self._client.scan(
                cursor=cursor, match=pattern, count=200
            )
            if keys:
                await self._client.delete(*keys)
            if cursor == 0:
                break

    async def keys(self, pattern: str | None = None) -> list[str]:
        # SCAN itératif : KEYS * bloque le serveur Redis le temps du scan
        # complet — dangereux sur un gros dataset en production.
        pattern = pattern or "*"
        found: list[str] = []
        cursor = 0
        while True:
            cursor, batch = await self._client.scan(
                cursor=cursor, match=pattern, count=500
            )
            found.extend(batch)
            if cursor == 0:
                return found

    async def ttl(self, key: str) -> float | None:
        val = await self._client.ttl(key)
        return float(val) if val >= 0 else None

    async def ping(self) -> bool:
        try:
            await self._client.ping()
            return True
        except Exception:
            return False

    def stats(self) -> dict:
        return {"backend": "redis", "url": self._url[:30]}
