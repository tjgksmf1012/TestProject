"""통화 방 보관소 — 지금 누가 붙어 있는가.

판단은 `signaling.py` 에 있습니다. 여기는 소켓을 들고 있는 부분입니다.

## ⚠️ 이 보관소는 **프로세스 메모리**에 있습니다

즉 API 를 워커 여러 개로 띄우면 **같은 회의의 두 사람이 서로를 못
봅니다.** 각자 다른 워커에 붙으면 서로 다른 방에 들어가고, offer 를
보내도 상대가 그 워커에 없어서 조용히 버려집니다. **오류가 안 납니다.**

지금은 워커가 하나라 문제가 없고(`docker/Dockerfile.api` 의 CMD 에
`--workers` 가 없습니다), 그 사실을 테스트가 지킵니다
(`test_packaging.py`). 워커를 늘리려면 이 보관소를 Redis pub/sub 으로
옮겨야 합니다 — 그건 별개 작업이고, 늘리는 사람이 이 주석을 보게
하는 것이 여기서 할 수 있는 최선입니다.

⚠️ **이 환경에서는 실제 통화를 해 볼 수 없습니다.** 네트워크가 없어
WebRTC 연결이 성립하지 않습니다. 여기서 검증되는 것은 **주선 규칙**까지
이고, 목소리가 실제로 오가는지는 `docs/09` 실험 6 에서 확인합니다.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from teamflow.call.signaling import (
    Decision,
    Peer,
    RoomState,
    can_join,
    describe,
    join,
    leave,
    plan_relay,
)
from teamflow.storage.pubsub import PubSubBus

logger = logging.getLogger(__name__)

#: 소켓 하나에 보내는 함수. WebSocket 을 직접 들고 있지 않은 이유는
#: 테스트에서 가짜 소켓을 넣기 위해서입니다.
Send = Callable[[dict], Awaitable[None]]


def _peer_to_dict(peer: Peer) -> dict[str, Any]:
    return {
        "user_id": peer.user_id,
        "name": peer.name,
        "connection_id": peer.connection_id,
        "joined_at": peer.joined_at.isoformat(),
        "headphones": peer.headphones,
    }


def _peer_from_dict(raw: dict[str, Any]) -> Peer:
    joined_raw = raw.get("joined_at")
    joined_at = (
        datetime.fromisoformat(joined_raw)
        if isinstance(joined_raw, str)
        else datetime.now(UTC)
    )
    return Peer(
        user_id=int(raw["user_id"]),
        name=str(raw["name"]),
        connection_id=str(raw["connection_id"]),
        joined_at=joined_at,
        headphones=bool(raw.get("headphones", True)),
    )


class CallRooms:
    """회의별 통화 방.

    한 프로세스 안에서 여러 코루틴이 동시에 건드리므로 락을 씁니다.
    락 없이 dict 를 고치면 방 하나가 통째로 사라지는 경합이 납니다.
    멀티 인스턴스 배포에서 `attach_bus(bus)` 를 호출하면 Redis Pub/Sub 을 통해
    다른 인스턴스에 붙은 참가자 명단과 WebRTC 시그널(offer/answer/ice)을 동기화합니다.
    """

    def __init__(self) -> None:
        self._states: dict[int, RoomState] = {}
        self._senders: dict[str, Send] = {}
        self._closers: dict[str, Callable[[int, str], Awaitable[None]]] = {}
        # connection_id -> (project_id, user_id)
        self._conn_project: dict[str, tuple[int, int]] = {}
        self._lock = asyncio.Lock()
        self._instance_id = uuid4().hex
        self._bus: PubSubBus | None = None

    async def attach_bus(self, bus: PubSubBus) -> None:
        self._bus = bus
        await bus.subscribe("teamflow:call:*", self._on_bus_message)

    async def detach_bus(self) -> None:
        bus = self._bus
        self._bus = None
        if bus is not None and hasattr(bus, "unsubscribe"):
            await bus.unsubscribe("teamflow:call:*", self._on_bus_message)

    async def _on_bus_message(self, _channel: str, message: dict[str, Any]) -> None:
        if message.get("origin") == self._instance_id:
            return
        kind = message.get("kind")
        if kind == "evict_user":
            pid = message.get("project_id")
            uid = message.get("user_id")
            if (
                isinstance(pid, int)
                and not isinstance(pid, bool)
                and isinstance(uid, int)
                and not isinstance(uid, bool)
            ):
                reason = str(message.get("reason") or "권한이 회수되었습니다")
                await self._evict_user_local(pid, uid, reason=reason)
            return
        meeting_id = message.get("meeting_id")
        if not isinstance(meeting_id, int) or isinstance(meeting_id, bool):
            return

        if kind == "peer_join" and isinstance(message.get("peer"), dict):
            peer = _peer_from_dict(message["peer"])
            local_peers: list[dict[str, Any]] = []
            async with self._lock:
                state = self.state(meeting_id)
                stale = state.find(peer.user_id)
                self._states[meeting_id] = join(state, peer)
                if stale is not None and stale.connection_id != peer.connection_id:
                    self._senders.pop(stale.connection_id, None)
                local_peers = [
                    _peer_to_dict(p)
                    for p in self._states[meeting_id].peers
                    if p.connection_id in self._senders
                ]
            await self.announce(meeting_id)
            if local_peers and self._bus is not None:
                await self._bus.publish(
                    f"teamflow:call:{meeting_id}",
                    {
                        "origin": self._instance_id,
                        "kind": "peer_sync",
                        "meeting_id": meeting_id,
                        "peers": local_peers,
                    },
                )
            return

        if kind == "peer_sync" and isinstance(message.get("peers"), list):
            changed = False
            async with self._lock:
                state = self.state(meeting_id)
                for raw_peer in message["peers"]:
                    if not isinstance(raw_peer, dict):
                        continue
                    synced = _peer_from_dict(raw_peer)
                    existing = state.find(synced.user_id)
                    # 살아 있는 로컬 소켓을 지연된 원격 peer_sync 가 덮어쓰지 못하게 막는다.
                    if existing is not None:
                        if existing.connection_id == synced.connection_id:
                            continue
                        if (
                            existing.connection_id in self._senders
                            and existing.joined_at >= synced.joined_at
                        ):
                            continue
                        if synced.joined_at <= existing.joined_at:
                            continue
                    state = join(state, synced)
                    changed = True
                if changed:
                    self._states[meeting_id] = state
            if changed:
                await self.announce(meeting_id)
            return

        if kind == "peer_part" and isinstance(message.get("connection_id"), str):
            connection_id = message["connection_id"]
            async with self._lock:
                state = self.state(meeting_id)
                self._states[meeting_id] = leave(state, connection_id)
                if not self._states[meeting_id].peers:
                    self._states.pop(meeting_id, None)
            await self.announce(meeting_id)
            return

        if kind == "relay" and isinstance(message.get("to_connection"), str):
            send = self._senders.get(message["to_connection"])
            payload = message.get("payload")
            if send is not None and isinstance(payload, dict):
                try:
                    await asyncio.wait_for(send(payload), timeout=3.0)
                except Exception:
                    logger.debug(
                        "원격 중계 전송 실패 connection=%s", message["to_connection"]
                    )

    def state(self, meeting_id: int) -> RoomState:
        return self._states.get(meeting_id) or RoomState(meeting_id=meeting_id)

    async def try_join(
        self,
        peer: Peer,
        meeting_id: int,
        send: Send,
        *,
        project_id: int | None = None,
        close: Callable[[int, str], Awaitable[None]] | None = None,
    ) -> Decision:
        """방에 넣는다. 못 들어가면 이유를 돌려준다.

        같은 사람의 옛 연결이 있으면 밀어냅니다 — 새로고침해도 회의에
        남아 있어야 하고, 탭 둘을 열면 같은 목소리가 두 트랙에 들어갑니다.
        """
        stale_closer: Callable[[int, str], Awaitable[None]] | None = None
        async with self._lock:
            state = self.state(meeting_id)
            decision = can_join(state, peer.user_id)
            if not decision.allowed:
                return decision

            stale = state.find(peer.user_id)
            self._states[meeting_id] = join(state, peer)
            self._senders[peer.connection_id] = send
            if close is not None:
                self._closers[peer.connection_id] = close
            if project_id is not None:
                self._conn_project[peer.connection_id] = (project_id, peer.user_id)
            if stale is not None and stale.connection_id != peer.connection_id:
                self._senders.pop(stale.connection_id, None)
                self._conn_project.pop(stale.connection_id, None)
                stale_closer = self._closers.pop(stale.connection_id, None)
        if stale_closer is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    stale_closer(4000, "다른 창에서 통화에 연결되었습니다"), timeout=1.5
                )
        if self._bus is not None:
            await self._bus.publish(
                f"teamflow:call:{meeting_id}",
                {
                    "origin": self._instance_id,
                    "kind": "peer_join",
                    "meeting_id": meeting_id,
                    "peer": _peer_to_dict(peer),
                },
            )
        return decision

    async def part(self, meeting_id: int, connection_id: str) -> None:
        async with self._lock:
            state = self.state(meeting_id)
            self._states[meeting_id] = leave(state, connection_id)
            self._senders.pop(connection_id, None)
            self._closers.pop(connection_id, None)
            self._conn_project.pop(connection_id, None)
            # 아무도 없으면 방을 지웁니다. 안 지우면 회의가 늘수록
            # 빈 방이 쌓입니다.
            if not self._states[meeting_id].peers:
                self._states.pop(meeting_id, None)
        if self._bus is not None:
            await self._bus.publish(
                f"teamflow:call:{meeting_id}",
                {
                    "origin": self._instance_id,
                    "kind": "peer_part",
                    "meeting_id": meeting_id,
                    "connection_id": connection_id,
                },
            )

    async def _evict_user_local(
        self, project_id: int | None, user_id: int, *, reason: str
    ) -> None:
        victims: list[tuple[int, str, Callable[[int, str], Awaitable[None]] | None]] = []
        async with self._lock:
            for mid, state in list(self._states.items()):
                for p in list(state.peers):
                    if p.user_id != user_id:
                        continue
                    meta = self._conn_project.get(p.connection_id)
                    if project_id is not None and meta is not None and meta[0] != project_id:
                        continue
                    victims.append((mid, p.connection_id, self._closers.pop(p.connection_id, None)))
                    self._senders.pop(p.connection_id, None)
                    self._conn_project.pop(p.connection_id, None)
                    self._states[mid] = leave(self._states[mid], p.connection_id)
                if mid in self._states and not self._states[mid].peers:
                    self._states.pop(mid, None)
        for mid, _, closer in victims:
            if closer is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(closer(4003, reason), timeout=2.0)
            if mid in self._states:
                await self.announce(mid)

    async def evict_user(
        self, project_id: int | None, user_id: int, *, reason: str = "권한이 회수되었습니다"
    ) -> None:
        await self._evict_user_local(project_id, user_id, reason=reason)
        if self._bus is not None and project_id is not None:
            await self._bus.publish(
                "teamflow:call:control",
                {
                    "origin": self._instance_id,
                    "kind": "evict_user",
                    "project_id": project_id,
                    "user_id": user_id,
                    "reason": reason,
                },
            )

    async def evict_meeting(
        self, meeting_id: int, *, reason: str = "회의가 종료되었습니다"
    ) -> None:
        """회의 삭제·종료 시 해당 방의 모든 통화 WebSocket 을 즉시 정리한다."""
        closers: list[Callable[[int, str], Awaitable[None]]] = []
        async with self._lock:
            state = self._states.pop(meeting_id, None)
            if state is not None:
                for p in state.peers:
                    self._senders.pop(p.connection_id, None)
                    self._conn_project.pop(p.connection_id, None)
                    closer = self._closers.pop(p.connection_id, None)
                    if closer is not None:
                        closers.append(closer)
        for closer in closers:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(closer(4003, reason), timeout=2.0)

    async def relay(self, meeting_id: int, sender: Peer, message: dict) -> Decision:
        """한 사람에게 중계한다.

        ⚠️ 어디로 보낼지는 `plan_relay` 가 정합니다. 여기서 `to` 를 직접
        읽으면 그 검사들을 통째로 건너뜁니다.
        """
        state = self.state(meeting_id)
        plan = plan_relay(state, sender=sender, message=message)
        if not plan.allowed or plan.to_connection is None:
            return Decision(False, plan.code, plan.reason)

        send = self._senders.get(plan.to_connection)
        if send is None:
            if self._bus is not None:
                await self._bus.publish(
                    f"teamflow:call:{meeting_id}",
                    {
                        "origin": self._instance_id,
                        "kind": "relay",
                        "meeting_id": meeting_id,
                        "to_connection": plan.to_connection,
                        "payload": plan.payload or {},
                    },
                )
                return Decision(True)
            # 계획을 세운 사이에 상대가 끊어졌습니다. 보낸 쪽에는 방에
            # 없다고만 답합니다 — 여기서도 존재 여부를 흘리지 않습니다.
            return Decision(False, "not_in_room", "받을 사람이 통화에 없습니다")

        try:
            await asyncio.wait_for(send(plan.payload or {}), timeout=3.0)
        except Exception:
            logger.debug("중계 전송 실패 connection=%s", plan.to_connection)
            return Decision(False, "not_in_room", "받을 사람이 통화에 없습니다")
        return Decision(True)

    async def announce(self, meeting_id: int) -> None:
        """방에 있는 **전원**에게 지금 명단을 병렬·타임아웃으로 보낸다."""
        from teamflow.config import get_settings

        state = self.state(meeting_id)
        view = describe(state)
        settings = get_settings()
        base_body = {
            "kind": "roster",
            "meeting_id": view.meeting_id,
            "peers": view.peers,
            "warnings": view.warnings,
        }
        targets = [
            (peer, self._senders.get(peer.connection_id))
            for peer in state.peers
        ]
        targets = [(peer, send) for peer, send in targets if send is not None]
        if not targets:
            return

        async def _send_one(peer: Peer, send: Send) -> None:
            body = {
                **base_body,
                "ice_servers": settings.parse_ice_servers(user_id=peer.user_id),
            }
            try:
                await asyncio.wait_for(send(body), timeout=3.0)
            except Exception:
                logger.debug("명단 전송 실패 connection=%s", peer.connection_id)

        await asyncio.gather(*(_send_one(peer, send) for peer, send in targets))


#: 앱 하나가 쓰는 보관소. 프로세스 메모리라는 한계는 모듈 주석에.
rooms = CallRooms()
