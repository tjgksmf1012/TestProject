"""온라인 회의 실시간 자막 · 실시간 번역 룸 브로커 (Zoom 스타일).

핵심 설계:
  1. 화자 분리 지연 0ms: WebSocket 세션 쿠키로 이미 인증된 `user_id`·`user_name` 이
     곧 화자 이름표가 된다.
  2. 온디맨드 팬아웃 번역: 룸 내 청취자들이 구독한 대상 언어 집합(`target_langs`)만
     집계해 확정(`final`) 문장당 언어별 딱 1회만 번역한다.
     아무도 번역을 켜지 않았으면 번역 호출 0회 (지연 0ms, GPU 0%).
  3. 법적·윤리 가드레일(docs/07): 실시간 자막은 메모리 스트림 전용(휘발성)이며
     동의 없는 오디오/텍스트 영구 저장을 하지 않는다.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import WebSocket
from fastapi.concurrency import run_in_threadpool

_PACKAGES_DIR = str(Path(__file__).resolve().parents[3] / "packages")
if _PACKAGES_DIR not in sys.path:
    sys.path.insert(0, _PACKAGES_DIR)

from teamflow_ai.client import LocalAiHubClient  # noqa: E402
from teamflow_ai.streaming_asr import DEFAULT_LIVE_ASR_MODEL, StreamingAsrSession  # noqa: E402
from teamflow_ai.translator import SUPPORTED_LANGUAGES  # noqa: E402

logger = logging.getLogger(__name__)


@dataclass
class CaptionParticipant:
    connection_id: str
    meeting_id: int
    user_id: int
    user_name: str
    websocket: WebSocket
    source_lang: str = "auto"
    target_lang: str = "none"  # "none" 또는 SUPPORTED_LANGUAGES 키
    asr_session: StreamingAsrSession = field(init=False)

    def __post_init__(self) -> None:
        self.asr_session = StreamingAsrSession(
            session_id=f"m{self.meeting_id}-u{self.user_id}",
            language=None if self.source_lang == "auto" else self.source_lang,
            model_name=DEFAULT_LIVE_ASR_MODEL,
        )


class CaptionRoomManager:
    """회의 ID 별 실시간 자막·번역 WebSocket 룸 관리자."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._rooms: dict[int, dict[str, CaptionParticipant]] = {}

    async def join(self, participant: CaptionParticipant) -> None:
        async with self._lock:
            self._rooms.setdefault(participant.meeting_id, {})[
                participant.connection_id
            ] = participant

    async def leave(self, meeting_id: int, connection_id: str) -> None:
        async with self._lock:
            room = self._rooms.get(meeting_id)
            if room is None:
                return
            room.pop(connection_id, None)
            if not room:
                self._rooms.pop(meeting_id, None)

    async def update_config(
        self,
        meeting_id: int,
        connection_id: str,
        *,
        source_lang: str | None = None,
        target_lang: str | None = None,
        asr_engine: str | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            participant = self._rooms.get(meeting_id, {}).get(connection_id)
            if participant is None:
                return {}
            if source_lang is not None:
                cleaned = source_lang.strip().lower() or "auto"
                participant.source_lang = cleaned
                participant.asr_session.language = None if cleaned == "auto" else cleaned
            if target_lang is not None:
                cleaned_t = target_lang.strip().lower() or "none"
                if cleaned_t != "none" and cleaned_t not in SUPPORTED_LANGUAGES:
                    cleaned_t = "none"
                participant.target_lang = cleaned_t
            if asr_engine is not None and asr_engine in {"faster-whisper", "qwen3", "fake"}:
                participant.asr_session.engine = asr_engine
            return {
                "type": "caption.config.ack",
                "source_lang": participant.source_lang,
                "target_lang": participant.target_lang,
                "supported_languages": SUPPORTED_LANGUAGES,
            }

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
        """자막 이벤트를 룸 참여자 전체에게 전달하며, 구독 중인 언어만 1회 번역한다."""
        translations: dict[str, str] = {}
        translation_ms = 0
        src_lang = str(event.get("language") or "ko")
        text = str(event.get("text") or "").strip()

        if is_final and text:
            subscribed = await self.active_target_languages(meeting_id)
            needed = sorted(lang for lang in subscribed if lang != src_lang)
            if needed:
                hub = LocalAiHubClient(base_url=ai_hub_url)
                for tgt in needed:
                    res = await run_in_threadpool(
                        hub.translate,
                        text,
                        source_lang=src_lang,
                        target_lang=tgt,
                        engine=translation_engine,
                    )
                    translations[tgt] = str(res.get("translated_text") or "")
                    translation_ms += int(res.get("latency_ms") or 0)

        payload = {
            "type": "caption.final" if is_final else "caption.partial",
            "segment_id": event.get("segment_id"),
            "speaker_id": speaker_id,
            "speaker_name": speaker_name,
            "text": text,
            "source_lang": src_lang,
            "translations": translations,
            "start_ms": event.get("start_ms", 0),
            "end_ms": event.get("end_ms", 0),
            "latency_ms": event.get("latency_ms", 0),
            "translation_latency_ms": translation_ms,
            "engine": event.get("engine", ""),
        }

        async with self._lock:
            recipients = list(self._rooms.get(meeting_id, {}).values())

        dead: list[str] = []
        for recipient in recipients:
            try:
                await recipient.websocket.send_json(payload)
            except Exception:
                dead.append(recipient.connection_id)

        for conn_id in dead:
            await self.leave(meeting_id, conn_id)


#: 프로세스 공유 실시간 자막 룸 브로커
caption_rooms = CaptionRoomManager()
