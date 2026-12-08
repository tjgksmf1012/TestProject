"""온라인 회의 실시간 자막 · 실시간 번역 룸 브로커 (Zoom 스타일).

핵심 설계:
  1. 화자 분리 지연 0ms: WebSocket 세션 쿠키로 이미 인증된 `user_id`·`user_name` 이
     곧 화자 이름표가 된다.
  2. 공유 GPU AI 허브(:8830) 단일화: 운영 환경에서는 `:8811` 프로세스 내부에
     CUDA ASR 모델을 중복 적재하지 않고 `:8830/v1/ws/live-caption` 으로 프록시한다.
  3. 온디맨드 팬아웃 번역: 룸 내 청취자들이 구독한 대상 언어 집합(`target_langs`)만
     집계해 확정(`final`) 문장당 언어별 딱 1회만 병렬 번역한다.
  4. 법적·윤리 가드레일(docs/07): 녹음 동의 없는 접속 차단, 동의 철회/강퇴/탈퇴/
     로그아웃/회의삭제 시 즉시 소켓 퇴출, 메모리 스트림 전용(휘발성).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import WebSocket
from fastapi.concurrency import run_in_threadpool

_PACKAGES_DIR = str(Path(__file__).resolve().parents[3] / "packages")
if _PACKAGES_DIR not in sys.path:
    sys.path.insert(0, _PACKAGES_DIR)

from teamflow_ai.client import LocalAiHubClient  # noqa: E402
from teamflow_ai.streaming_asr import (  # noqa: E402
    DEFAULT_LIVE_ASR_MODEL,
    StreamingAsrSession,
    validate_asr_engine,
)
from teamflow_ai.translator import SUPPORTED_LANGUAGES  # noqa: E402

logger = logging.getLogger(__name__)


def _is_hub_required() -> bool:
    return os.environ.get("AI_HUB_REQUIRED", "").strip().lower() in {"1", "true", "yes"}


@dataclass
class CaptionParticipant:
    connection_id: str
    meeting_id: int
    project_id: int
    user_id: int
    user_name: str
    websocket: WebSocket
    source_lang: str = "auto"
    target_lang: str = "none"  # "none" 또는 SUPPORTED_LANGUAGES 키
    asr_engine: str = "faster-whisper"
    asr_session: StreamingAsrSession | None = field(default=None, init=False)
    _hub_ws: Any = field(default=None, init=False, repr=False)
    _hub_reader_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _hub_send_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    @property
    def session_id(self) -> str:
        # 재접속 시에도 이전 segment_id 와 충돌하지 않도록 connection_id 접미 포함
        return f"m{self.meeting_id}-u{self.user_id}-{self.connection_id[:8]}"

    def _ensure_local_session(self) -> StreamingAsrSession:
        if self.asr_session is None:
            self.asr_session = StreamingAsrSession(
                session_id=self.session_id,
                language=None if self.source_lang == "auto" else self.source_lang,
                model_name=DEFAULT_LIVE_ASR_MODEL,
                engine=self.asr_engine,
            )
        return self.asr_session

    async def open_backend(
        self,
        *,
        ai_hub_url: str | None,
        on_hub_event: Callable[[dict[str, Any], bool], Awaitable[None]],
    ) -> None:
        """공유 AI 허브(:8830) 스트리밍 WS 프록시를 연다(테스트/오프라인 시 로컬 폴백)."""
        hub = LocalAiHubClient(base_url=ai_hub_url)
        if hub.prefer_inprocess:
            self._ensure_local_session()
            return

        try:
            import websockets

            ws = await websockets.connect(
                hub.ws_url("/v1/ws/live-caption"),
                additional_headers=hub.ws_headers() or None,
                open_timeout=2.0,
                max_size=1024 * 1024,
            )
            self._hub_ws = ws
            await self._send_hub_config()

            async def _reader() -> None:
                try:
                    async for raw in ws:
                        if not isinstance(raw, str):
                            continue
                        try:
                            msg = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(msg, dict):
                            continue
                        mtype = msg.get("type")
                        if mtype in {"caption.partial", "caption.final"}:
                            await on_hub_event(msg, mtype == "caption.final")
                        elif mtype in {"caption.error", "error"}:
                            with contextlib.suppress(Exception):
                                await self.websocket.send_json(
                                    {
                                        "type": "caption.error",
                                        "detail": str(msg.get("detail") or "실시간 자막 처리 오류"),
                                    }
                                )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug(
                        "AI Hub 자막 WS 리더 종료(conn=%s): %s", self.connection_id[:8], exc
                    )

            self._hub_reader_task = asyncio.create_task(_reader())
        except Exception as exc:
            if _is_hub_required():
                raise RuntimeError(f"공유 AI 허브(:8830) 자막 스트림 연결 실패: {exc}") from exc
            logger.warning("AI Hub 자막 WS 미연결, 인프로세스 ASR 로 폴백: %s", exc)
            self._hub_ws = None
            self._ensure_local_session()

    async def _send_hub_config(self) -> None:
        if self._hub_ws is None:
            return
        payload = {
            "type": "config",
            "session_id": self.session_id,
            "source_lang": self.source_lang,
            "target_langs": [],  # 룸 단위 팬아웃 번역은 CaptionRoomManager 가 수행
            "asr_engine": self.asr_engine,
            "asr_model": DEFAULT_LIVE_ASR_MODEL,
        }
        async with self._hub_send_lock:
            await self._hub_ws.send(json.dumps(payload))

    async def sync_config(self) -> None:
        if self._hub_ws is not None:
            with contextlib.suppress(Exception):
                await self._send_hub_config()
        elif self.asr_session is not None:
            self.asr_session.language = None if self.source_lang == "auto" else self.source_lang
            self.asr_session.engine = self.asr_engine

    async def push_pcm16(
        self,
        pcm_bytes: bytes,
        *,
        on_local_event: Callable[[dict[str, Any], bool], Awaitable[None]],
    ) -> None:
        if self._hub_ws is not None:
            async with self._hub_send_lock:
                await self._hub_ws.send(pcm_bytes)
            return
        sess = self._ensure_local_session()
        events = await run_in_threadpool(sess.push_pcm16, pcm_bytes)
        for ev in events:
            await on_local_event(ev.to_dict(), ev.status == "final")

    async def flush(
        self,
        *,
        on_local_event: Callable[[dict[str, Any], bool], Awaitable[None]],
    ) -> None:
        if self._hub_ws is not None:
            async with self._hub_send_lock:
                await self._hub_ws.send(json.dumps({"type": "flush"}))
            return
        sess = self._ensure_local_session()
        final_ev = await run_in_threadpool(sess.flush)
        if final_ev is not None:
            await on_local_event(final_ev.to_dict(), True)

    async def close_backend(self) -> None:
        task = self._hub_reader_task
        self._hub_reader_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(Exception):
                await task
        ws = self._hub_ws
        self._hub_ws = None
        if ws is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.close(), timeout=1.5)


class CaptionRoomManager:
    """회의 ID 별 실시간 자막·번역 WebSocket 룸 관리자."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._rooms: dict[int, dict[str, CaptionParticipant]] = {}
        self._room_started_mono: dict[int, float] = {}
        self._room_seq: dict[int, int] = {}

    async def join(self, participant: CaptionParticipant) -> None:
        async with self._lock:
            room = self._rooms.setdefault(participant.meeting_id, {})
            if participant.meeting_id not in self._room_started_mono:
                self._room_started_mono[participant.meeting_id] = time.monotonic()
                self._room_seq[participant.meeting_id] = 0
            room[participant.connection_id] = participant

    async def leave(self, meeting_id: int, connection_id: str) -> None:
        participant: CaptionParticipant | None = None
        async with self._lock:
            room = self._rooms.get(meeting_id)
            if room is None:
                return
            participant = room.pop(connection_id, None)
            if not room:
                self._rooms.pop(meeting_id, None)
                self._room_started_mono.pop(meeting_id, None)
                self._room_seq.pop(meeting_id, None)
        if participant is not None:
            await participant.close_backend()

    async def evict_user(
        self,
        project_id: int | None,
        user_id: int,
        *,
        reason: str = "권한이 회수되었습니다",
    ) -> None:
        """강퇴·탈퇴·동의 철회·로그아웃 시 활성 실시간 자막 소켓을 즉시 종료한다."""
        victims: list[CaptionParticipant] = []
        async with self._lock:
            for mid, room in list(self._rooms.items()):
                for cid, p in list(room.items()):
                    if p.user_id != user_id:
                        continue
                    if project_id is not None and p.project_id != project_id:
                        continue
                    victims.append(room.pop(cid))
                if not room:
                    self._rooms.pop(mid, None)
                    self._room_started_mono.pop(mid, None)
                    self._room_seq.pop(mid, None)
        for victim in victims:
            await victim.close_backend()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    victim.websocket.close(code=4003, reason=reason), timeout=2.0
                )

    async def evict_meeting(
        self,
        meeting_id: int,
        *,
        reason: str = "회의가 종료되어 실시간 자막이 닫혔습니다",
    ) -> None:
        """회의 삭제·종료·동의 거부 시 해당 회의의 모든 실시간 자막 소켓을 즉시 정리한다."""
        victims: list[CaptionParticipant] = []
        async with self._lock:
            room = self._rooms.pop(meeting_id, None) or {}
            self._room_started_mono.pop(meeting_id, None)
            self._room_seq.pop(meeting_id, None)
            victims.extend(room.values())
        for victim in victims:
            await victim.close_backend()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    victim.websocket.close(code=4003, reason=reason), timeout=2.0
                )

    async def update_config(
        self,
        meeting_id: int,
        connection_id: str,
        *,
        source_lang: str | None = None,
        target_lang: str | None = None,
        asr_engine: str | None = None,
        allow_engine_override: bool = False,
    ) -> dict[str, Any]:
        participant: CaptionParticipant | None = None
        async with self._lock:
            participant = self._rooms.get(meeting_id, {}).get(connection_id)
            if participant is None:
                return {}
            if source_lang is not None:
                cleaned = source_lang.strip().lower() or "auto"
                if cleaned != "auto" and cleaned not in SUPPORTED_LANGUAGES:
                    cleaned = "auto"
                participant.source_lang = cleaned
            if target_lang is not None:
                cleaned_t = target_lang.strip().lower() or "none"
                if cleaned_t != "none" and cleaned_t not in SUPPORTED_LANGUAGES:
                    cleaned_t = "none"
                participant.target_lang = cleaned_t
            if allow_engine_override and asr_engine is not None:
                with contextlib.suppress(ValueError):
                    participant.asr_engine = validate_asr_engine(asr_engine)
            ack = {
                "type": "caption.config.ack",
                "source_lang": participant.source_lang,
                "target_lang": participant.target_lang,
                "supported_languages": SUPPORTED_LANGUAGES,
            }
        await participant.sync_config()
        return ack

    async def active_target_languages(self, meeting_id: int) -> set[str]:
        async with self._lock:
            room = self._rooms.get(meeting_id, {})
            return {
                p.target_lang
                for p in room.values()
                if p.target_lang
                and p.target_lang != "none"
                and p.target_lang in SUPPORTED_LANGUAGES
            }

    async def broadcast_caption(
        self,
        *,
        meeting_id: int,
        speaker_id: int,
        speaker_name: str,
        event: dict[str, Any],
        is_final: bool,
        ai_hub_url: str | None = None,
        translation_engine: str | None = None,
    ) -> None:
        """자막 이벤트를 룸 참여자 전체에게 병렬·타임아웃으로 전달하며, 구독 언어만 1회 번역한다."""
        translations: dict[str, str] = {}
        translation_ms = 0
        src_lang = str(event.get("language") or "ko")
        if src_lang not in SUPPORTED_LANGUAGES:
            src_lang = "ko"
        text = str(event.get("text") or "").strip()

        if is_final and text:
            subscribed = await self.active_target_languages(meeting_id)
            needed = sorted(lang for lang in subscribed if lang != src_lang)
            if needed:
                hub = LocalAiHubClient(base_url=ai_hub_url)

                async def _translate_one(tgt: str) -> tuple[str, str, int]:
                    try:
                        res = await run_in_threadpool(
                            hub.translate,
                            text,
                            source_lang=src_lang,
                            target_lang=tgt,
                            engine=translation_engine,
                        )
                        return (
                            tgt,
                            str(res.get("translated_text") or ""),
                            int(res.get("latency_ms") or 0),
                        )
                    except Exception as exc:
                        logger.warning("자막 팬아웃 번역 실패(%s->%s): %s", src_lang, tgt, exc)
                        return tgt, "", 0

                results = await asyncio.gather(*(_translate_one(tgt) for tgt in needed))
                for tgt, translated_text, lat_ms in results:
                    if translated_text:
                        translations[tgt] = translated_text
                        translation_ms = max(translation_ms, lat_ms)

        # 공용 룸 타임라인 기준 시각 + 모노토닉 시퀀스 계산
        async with self._lock:
            recipients = list(self._rooms.get(meeting_id, {}).values())
            started_mono = self._room_started_mono.get(meeting_id)
            room_now_ms = (
                int((time.monotonic() - started_mono) * 1000)
                if started_mono is not None
                else 0
            )
            seq = self._room_seq.get(meeting_id, 0) + 1
            self._room_seq[meeting_id] = seq

        raw_start = int(event.get("start_ms") or 0)
        raw_end = int(event.get("end_ms") or 0)
        dur_ms = max(0, raw_end - raw_start)
        aligned_end = max(room_now_ms, raw_end)
        aligned_start = max(0, aligned_end - dur_ms)

        payload = {
            "type": "caption.final" if is_final else "caption.partial",
            "seq": seq,
            "segment_id": event.get("segment_id"),
            "speaker_id": speaker_id,
            "speaker_name": speaker_name,
            "text": text,
            "source_lang": src_lang,
            "translations": translations,
            "start_ms": aligned_start,
            "end_ms": aligned_end,
            "latency_ms": event.get("latency_ms", 0),
            "translation_latency_ms": translation_ms,
            "engine": event.get("engine", ""),
        }

        if not recipients:
            return

        async def _send_one(recipient: CaptionParticipant) -> CaptionParticipant | None:
            try:
                await asyncio.wait_for(recipient.websocket.send_json(payload), timeout=3.0)
                return None
            except Exception:
                return recipient

        send_results = await asyncio.gather(*(_send_one(r) for r in recipients))
        dead = [r for r in send_results if r is not None]
        for victim in dead:
            await self.leave(meeting_id, victim.connection_id)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    victim.websocket.close(code=1001, reason="연결 응답 시간 초과"), timeout=1.0
                )


#: 프로세스 공유 실시간 자막 룸 브로커
caption_rooms = CaptionRoomManager()
