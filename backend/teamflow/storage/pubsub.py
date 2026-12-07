"""멀티 인스턴스 실시간 브로드캐스트용 경량 Pub/Sub 버스.

단일 프로세스(로컬·SQLite)에서는 붙이지 않아 기존 메모리 동작과 100% 동일하고,
`REDIS_PUBSUB_ENABLED=true` 환경(Vercel Fluid Compute / 다중 컨테이너)에서는
Redis Pub/Sub 을 통해 채팅 메시지와 통화 시그널링을 인스턴스 간 중계한다.

중립 계층(`teamflow.storage`)에 두어 채팅·통화·기여도 간 의존성 경계를 유지한다.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

logger = logging.getLogger(__name__)

PubSubHandler = Callable[[str, dict[str, Any]], Awaitable[None]]


class PubSubBus(Protocol):
    async def publish(self, channel: str, message: dict[str, Any]) -> None: ...

    async def subscribe(self, pattern: str, handler: PubSubHandler) -> None: ...

    async def close(self) -> None: ...


class MemoryPubSubBus:
    """테스트·단일 프로세스 멀티 허브 시뮬레이션용 인메모리 Pub/Sub 버스."""

    def __init__(self) -> None:
        self._subs: list[tuple[str, PubSubHandler]] = []

    async def subscribe(self, pattern: str, handler: PubSubHandler) -> None:
        self._subs.append((pattern, handler))

    async def publish(self, channel: str, message: dict[str, Any]) -> None:
        payload = json.loads(json.dumps(message))
        for pattern, handler in list(self._subs):
            if fnmatch.fnmatch(channel, pattern):
                await handler(channel, payload)

    async def close(self) -> None:
        self._subs.clear()


class RedisPubSubBus:
    """`redis.asyncio` 기반 멀티 인스턴스 Pub/Sub 버스."""

    def __init__(self, redis_url: str) -> None:
        self._redis_url = redis_url
        self._client: Any | None = None
        self._pubsub: Any | None = None
        self._handlers: dict[str, list[PubSubHandler]] = {}
        self._listener: asyncio.Task[None] | None = None
        self._closed = False

    def _ensure_client(self) -> Any:
        if self._client is None:
            import redis.asyncio as aioredis

            self._client = aioredis.from_url(
                self._redis_url,
                decode_responses=True,
                socket_timeout=10.0,
                socket_connect_timeout=5.0,
                health_check_interval=30,
                retry_on_timeout=True,
            )
        return self._client

    async def subscribe(self, pattern: str, handler: PubSubHandler) -> None:
        self._handlers.setdefault(pattern, []).append(handler)
        client = self._ensure_client()
        if self._pubsub is None:
            self._pubsub = client.pubsub()
        await self._pubsub.psubscribe(pattern)
        if self._listener is None or self._listener.done():
            self._listener = asyncio.create_task(self._listen_loop())

    async def publish(self, channel: str, message: dict[str, Any]) -> None:
        if self._closed:
            return
        try:
            client = self._ensure_client()
            await asyncio.wait_for(client.publish(channel, json.dumps(message)), timeout=5.0)
        except Exception as exc:
            logger.warning("Redis Pub/Sub 발행 실패 channel=%s: %s", channel, exc)

    async def _reconnect_pubsub(self) -> None:
        if self._pubsub is not None:
            with contextlib.suppress(Exception):
                await self._pubsub.aclose()
            self._pubsub = None
        if self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.aclose()
            self._client = None
        client = self._ensure_client()
        self._pubsub = client.pubsub()
        for pattern in list(self._handlers.keys()):
            await self._pubsub.psubscribe(pattern)

    async def _listen_loop(self) -> None:
        backoff = 1.0
        while not self._closed:
            try:
                if self._pubsub is None:
                    await self._reconnect_pubsub()
                assert self._pubsub is not None
                msg = await self._pubsub.get_message(
                    ignore_subscribe_messages=True, timeout=1.0
                )
                backoff = 1.0
                if not msg or msg.get("type") not in ("pmessage", "message"):
                    await asyncio.sleep(0.02)
                    continue
                channel = str(msg.get("channel") or "")
                pattern = str(msg.get("pattern") or "")
                raw = msg.get("data")
                if not isinstance(raw, str):
                    continue
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict):
                    continue
                targets = list(self._handlers.get(pattern, []))
                if not targets:
                    for registered, handlers in self._handlers.items():
                        if fnmatch.fnmatch(channel, registered):
                            targets.extend(handlers)
                for handler in targets:
                    try:
                        await handler(channel, payload)
                    except Exception:
                        logger.exception("Redis Pub/Sub 핸들러 처리 실패 channel=%s", channel)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._closed:
                    break
                logger.warning(
                    "Redis Pub/Sub 연결 끊김 — %.1f초 후 재연결합니다: %s",
                    backoff,
                    exc,
                )
                if self._pubsub is not None:
                    with contextlib.suppress(Exception):
                        await self._pubsub.aclose()
                    self._pubsub = None
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 2.0)

    async def close(self) -> None:
        self._closed = True
        if self._listener is not None:
            self._listener.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._listener
            self._listener = None
        if self._pubsub is not None:
            with contextlib.suppress(Exception):
                await self._pubsub.aclose()
            self._pubsub = None
        if self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.aclose()
            self._client = None
        self._handlers.clear()
