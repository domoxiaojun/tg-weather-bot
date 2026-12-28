from typing import final
import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar, Protocol, cast

import redis.asyncio as redis
from loguru import logger

from core.config import settings


T = TypeVar("T")


class RedisClient(Protocol):
    async def ping(self) -> bool: ...
    async def get(self, name: str) -> str | None: ...
    async def set(self, name: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool | None: ...
    async def setex(self, name: str, time: int, value: str) -> bool: ...
    async def delete(self, name: str) -> int: ...
    async def aclose(self) -> None: ...


@final
class CacheManager:
    """Async Redis cache with an in-memory TTL fallback."""

    def __init__(self):
        self.redis: RedisClient | None = None
        # Stores (expires_at, json_value, utf8_byte_size) in LRU order (oldest first).
        self._memory_cache: dict[str, tuple[(float) | None, str, int]] = {}
        self._memory_cache_bytes = 0
        self._memory_cache_max_bytes = 32 * 1024 * 1024
        self._redis_unavailable_until = 0.0
        self._redis_logged_ready = False
        self._last_memory_cleanup = 0.0
        self._memory_cache_max_items = 2048
        self._inflight: dict[str, asyncio.Task[object]] = {}
        self._redis_init_lock = asyncio.Lock()
        self._hits = 0
        self._misses = 0
        self._single_flight_joins = 0

    def stats(self) -> dict[str, object]:
        total = self._hits + self._misses
        hit_rate = round((self._hits / total) * 100.0, 1) if total > 0 else 0.0
        return {
            "backend": "redis" if self.redis is not None else "memory",
            "hits": self._hits,
            "misses": self._misses,
            "hit_rate_pct": hit_rate,
            "single_flight_joins": self._single_flight_joins,
            "memory_items": len(self._memory_cache),
            "memory_bytes": self._memory_cache_bytes,
            "inflight": len(self._inflight),
        }

    def _pop_memory(self, key: str) -> tuple[(float) | None, str, int] | None:
        entry = self._memory_cache.pop(key, None)
        if entry is not None:
            self._memory_cache_bytes = max(0, self._memory_cache_bytes - entry[2])
        return entry

    def _put_memory(self, key: str, expires_at: (float) | None, json_value: str) -> None:
        _ = self._pop_memory(key)
        byte_size = len(json_value.encode("utf-8"))
        self._memory_cache[key] = (expires_at, json_value, byte_size)
        self._memory_cache_bytes += byte_size

    def _touch_memory(self, key: str, entry: tuple[(float) | None, str, int]) -> None:
        # Refresh recency in O(1) using dict insertion order.
        _ = self._memory_cache.pop(key, None)
        self._memory_cache[key] = entry

    def _cleanup_memory_cache(self):
        now = time.monotonic()
        over_budget = (
            len(self._memory_cache) > self._memory_cache_max_items
            or self._memory_cache_bytes > self._memory_cache_max_bytes
        )
        if now - self._last_memory_cleanup < 60 and not over_budget:
            return

        self._last_memory_cleanup = now
        expired_keys = [
            key
            for key, (expires_at, _, _) in self._memory_cache.items()
            if expires_at is not None and expires_at <= now
        ]
        for key in expired_keys:
            _ = self._pop_memory(key)

        # Evict least-recently-used entries in O(1) per eviction.
        while (
            self._memory_cache
            and (
                len(self._memory_cache) > self._memory_cache_max_items
                or self._memory_cache_bytes > self._memory_cache_max_bytes
            )
        ):
            oldest_key = next(iter(self._memory_cache))
            _ = self._pop_memory(oldest_key)

    async def _get_redis(self):
        if self.redis is not None:
            return self.redis

        if time.monotonic() < self._redis_unavailable_until:
            return None

        async with self._redis_init_lock:
            # Another coroutine may have finished (or failed) initialization
            # while this one waited on the lock.
            if self.redis is not None:
                return self.redis
            if time.monotonic() < self._redis_unavailable_until:
                return None

            client = cast(RedisClient, cast(object, redis.from_url(
                settings.redis_url,
                decode_responses=True,
                socket_connect_timeout=5,
                socket_timeout=5,
            )))
            try:
                _ = await client.ping()
            except Exception as e:
                logger.warning(f"Redis连接失败: {e}，将使用内存缓存")
                try:
                    await client.aclose()
                except Exception:
                    pass
                self._redis_unavailable_until = time.monotonic() + 30
                return None

            # Publish only after the ping succeeded so other coroutines never
            # observe an unverified client.
            self.redis = client
            if not self._redis_logged_ready:
                logger.info("Redis连接成功")
                self._redis_logged_ready = True
            return client

    async def _mark_redis_failed(self, error: Exception, failed_client: RedisClient | None = None):
        async with self._redis_init_lock:
            if failed_client is not None and self.redis is not failed_client:
                return
            logger.error(f"Redis操作失败: {error}，临时切换到内存缓存")
            client = self.redis
            self.redis = None
            self._redis_unavailable_until = time.monotonic() + 30
            if client is not None:
                try:
                    await client.aclose()
                except Exception:
                    pass

    async def get(self, key: str) -> (object) | None:
        """获取缓存"""
        redis_client = None
        raw_redis_value: str | None = None
        try:
            redis_client = await self._get_redis()
            if redis_client:
                raw_redis_value = await redis_client.get(key)
        except Exception as e:
            logger.error(f"缓存读取失败: {e}")
            if redis_client is not None:
                await self._mark_redis_failed(e, redis_client)
            redis_client = None

        if raw_redis_value is not None:
            try:
                parsed = cast(object, json.loads(raw_redis_value))
                self._hits += 1
                return parsed
            except json.JSONDecodeError as err:
                logger.warning(f"缓存条目损坏，跳过并删除 key={key}: {err}")
                if redis_client is not None:
                    try:
                        _ = await redis_client.delete(key)
                    except Exception:
                        pass

        self._cleanup_memory_cache()
        cached = self._memory_cache.get(key)
        if not cached:
            self._misses += 1
            return None

        expires_at, json_value, _byte_size = cached
        if expires_at is not None and expires_at <= time.monotonic():
            _ = self._pop_memory(key)
            self._misses += 1
            return None

        if redis_client is None:
            self._touch_memory(key, cached)
        else:
            # Backfill Redis with the remaining TTL, then drop the local copy.
            try:
                if expires_at is None:
                    inserted = await redis_client.set(key, json_value, nx=True)
                else:
                    remaining = max(1, int(expires_at - time.monotonic()))
                    inserted = await redis_client.set(key, json_value, ex=remaining, nx=True)
                if self._memory_cache.get(key) == cached:
                    _ = self._pop_memory(key)
                if not inserted:
                    concurrent_value = await redis_client.get(key)
                    if concurrent_value is not None:
                        self._hits += 1
                        return cast(object, json.loads(concurrent_value))
            except Exception as e:
                logger.debug(f"缓存回填 Redis 失败: {e}")
        self._hits += 1
        return cast(object, json.loads(json_value))

    async def set(self, key: str, value: object, ttl: (int) | None = None):
        """
        设置缓存
        ttl: 过期时间（秒），None=永久
        """
        try:
            json_value = json.dumps(value, ensure_ascii=False)
        except Exception as e:
            logger.error(f"缓存序列化失败: {e}")
            return

        if ttl is not None and ttl <= 0:
            await self.delete(key)
            return

        redis_client: RedisClient | None = None
        try:
            redis_client = await self._get_redis()
            if redis_client:
                if ttl is not None:
                    _ = await redis_client.setex(key, ttl, json_value)
                else:
                    _ = await redis_client.set(key, json_value)
                _ = self._pop_memory(key)
                return
        except Exception as e:
            logger.error(f"缓存写入失败: {e}")
            if redis_client is not None:
                await self._mark_redis_failed(e, redis_client)

        expires_at = time.monotonic() + ttl if ttl is not None else None
        self._put_memory(key, expires_at, json_value)
        self._cleanup_memory_cache()

    async def delete(self, key: str):
        """删除缓存"""
        redis_client: RedisClient | None = None
        try:
            redis_client = await self._get_redis()
            if redis_client:
                _ = await redis_client.delete(key)
        except Exception as e:
            logger.error(f"缓存删除失败: {e}")
            if redis_client is not None:
                await self._mark_redis_failed(e, redis_client)
        finally:
            _ = self._pop_memory(key)

    async def get_or_set(
        self,
        key: str,
        factory: Callable[[], Awaitable[T | None]],
        ttl: (int) | None | Callable[[T], (int) | None] = None,
        *,
        force_refresh: bool = False,
    ) -> object:
        """Return a cached value or share one in-flight async factory call.

        Only non-``None`` results are cached. Waiting callers are shielded from
        cancelling the shared task, so one Telegram request timing out cannot
        abort a provider request that other callers are awaiting.
        """
        if not force_refresh:
            cached = await self.get(key)
            if cached is not None:
                return cached

        flight_key = f"__refresh__:{key}" if force_refresh else key
        existing = self._inflight.get(flight_key)
        if existing is not None:
            self._single_flight_joins += 1
            logger.debug(f"Cache single-flight join: {key}")
            return await asyncio.shield(existing)

        async def load_value() -> object:
            # A second read closes the small race with another process writing
            # Redis between the caller's initial lookup and task creation.
            if not force_refresh:
                cached_value = await self.get(key)
                if cached_value is not None:
                    return cached_value

            value = await factory()
            if value is not None:
                resolved_ttl = ttl(value) if callable(ttl) else ttl
                await self.set(key, value, ttl=resolved_ttl)
            return value

        task: asyncio.Task[object] = asyncio.create_task(load_value())
        self._inflight[flight_key] = task

        def discard_finished(done_task: asyncio.Task[object]) -> None:
            if self._inflight.get(flight_key) is done_task:
                _ = self._inflight.pop(flight_key, None)
            if not done_task.cancelled():
                _ = done_task.exception()

        task.add_done_callback(discard_finished)
        return await asyncio.shield(task)

    async def cancel_inflight(self):
        """Cancel and drain outstanding loaders during application shutdown."""
        tasks = list(dict.fromkeys(self._inflight.values()))
        self._inflight.clear()
        for task in tasks:
            if not task.done():
                _ = task.cancel()
        if tasks:
            _ = await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self):
        """Close Redis connection when the application shuts down."""
        await self.cancel_inflight()
        if self.redis is not None:
            await self.redis.aclose()
            self.redis = None


# 全局单例
cache = CacheManager()
