"""공유 로컬 GPU AI 허브 클라이언트 (`http://127.0.0.1:8830` + 인프로세스 폴백).

실사용 TeamFlow(:8811)와 AI Showcase(:8820)가 동일 인터페이스로 호출한다:
  - 허브 서버(:8830)가 떠 있으면 HTTP 로 위임 → 단일 프로세스 RTX 4090 VRAM 공유!
  - 허브가 안 떠 있거나 테스트(pytest) 환경이면 `packages/teamflow_ai` 함수를
    안전하게 인프로세스로 직접 호출한다 (테스트·개발 시 별도 서버 기동 불필요).
"""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from teamflow_ai.intelligence import (
    analyze_inefficiencies,
    analyze_meeting,
    answer_with_citations,
    build_pre_meeting_brief,
    classify_utterances,
    draft_task_from_chat,
)
from teamflow_ai.model_registry import registry
from teamflow_ai.streaming_asr import DEFAULT_LIVE_ASR_MODEL, transcribe_audio_file
from teamflow_ai.translator import (
    SUPPORTED_LANGUAGES,
    compare_translation_engines,
    translate_text,
)

logger = logging.getLogger(__name__)


class LocalAiHubClient:
    """로컬 AI 허브 HTTP 클라이언트 + 자동 인프로세스 폴백."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        timeout: float = 120.0,
        prefer_inprocess: bool | None = None,
    ) -> None:
        self.base_url = (base_url or os.environ.get("AI_HUB_URL", "http://127.0.0.1:8830")).rstrip(
            "/"
        )
        self.timeout = timeout
        if prefer_inprocess is None:
            prefer_inprocess = os.environ.get("TEAMFLOW_AI_FAKE", "").strip().lower() in {
                "1",
                "true",
                "yes",
            } or bool(os.environ.get("PYTEST_CURRENT_TEST"))
        self.prefer_inprocess = prefer_inprocess

    def _post_hub(self, path: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        if self.prefer_inprocess:
            return None
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(f"{self.base_url}{path}", json=payload)
                resp.raise_for_status()
                return resp.json()
        except Exception as exc:
            logger.debug("AI Hub(%s%s) 미응답, 인프로세스 폴백: %s", self.base_url, path, exc)
            return None

    def _get_hub(self, path: str) -> dict[str, Any] | None:
        if self.prefer_inprocess:
            return None
        try:
            with httpx.Client(timeout=5.0) as client:
                resp = client.get(f"{self.base_url}{path}")
                resp.raise_for_status()
                return resp.json()
        except Exception:
            return None

    def gpu_status(self) -> dict[str, Any]:
        remote = self._get_hub("/v1/gpu/status")
        if remote is not None:
            remote["via_hub"] = True
            return remote
        return {
            **registry.status(),
            "supported_languages": SUPPORTED_LANGUAGES,
            "default_live_asr_model": DEFAULT_LIVE_ASR_MODEL,
            "via_hub": False,
        }

    def gpu_unload(self, slot: str | None = None) -> dict[str, Any]:
        remote = self._post_hub("/v1/gpu/unload", {"slot": slot})
        if remote is not None:
            return remote
        unloaded = registry.unload(slot)
        return {"unloaded": unloaded, **registry.status()}

    def transcribe_file(
        self,
        data: bytes,
        *,
        filename: str,
        engine: str = "faster-whisper",
        model_name: str = DEFAULT_LIVE_ASR_MODEL,
        language: str | None = None,
        diarize: bool = True,
        num_speakers: int | None = None,
    ) -> dict[str, Any]:
        if not self.prefer_inprocess:
            try:
                files = {"file": (filename, data, "application/octet-stream")}
                form: dict[str, Any] = {
                    "engine": engine,
                    "model_name": model_name,
                    "language": language or "auto",
                    "diarize": "true" if diarize else "false",
                }
                if num_speakers is not None:
                    form["num_speakers"] = str(num_speakers)
                with httpx.Client(timeout=max(self.timeout, 300.0)) as client:
                    resp = client.post(f"{self.base_url}/v1/stt/file", files=files, data=form)
                    resp.raise_for_status()
                    return resp.json()
            except Exception as exc:
                logger.debug("AI Hub 파일 전사 폴백: %s", exc)
        return transcribe_audio_file(
            data,
            filename=filename,
            engine=engine,
            model_name=model_name,
            language=language,
            diarize=diarize,
            num_speakers=num_speakers,
        )

    def translate(
        self,
        text: str,
        *,
        source_lang: str = "ko",
        target_lang: str = "en",
        engine: str | None = None,
        glossary: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        remote = self._post_hub(
            "/v1/translate",
            {
                "text": text,
                "source_lang": source_lang,
                "target_lang": target_lang,
                "engine": engine,
                "glossary": glossary,
            },
        )
        if remote is not None:
            return remote
        return translate_text(
            text,
            source_lang=source_lang,
            target_lang=target_lang,
            engine=engine,
            glossary=glossary,
        ).to_dict()

    def translate_compare(
        self,
        text: str,
        *,
        source_lang: str = "ko",
        target_lang: str = "en",
        engines: list[str] | None = None,
        glossary: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        remote = self._post_hub(
            "/v1/translate/compare",
            {
                "text": text,
                "source_lang": source_lang,
                "target_lang": target_lang,
                "engines": engines or ["qwen", "nllb"],
                "glossary": glossary,
            },
        )
        if remote is not None:
            return remote
        return {
            "results": compare_translation_engines(
                text,
                source_lang=source_lang,
                target_lang=target_lang,
                engines=engines,
                glossary=glossary,
            )
        }

    def classify_utterances(
        self, utterances: list[dict[str, Any]], *, mode: str = "hybrid"
    ) -> dict[str, Any]:
        remote = self._post_hub("/v1/analyze/utterances", {"utterances": utterances, "mode": mode})
        if remote is not None:
            return remote
        return classify_utterances(utterances, mode=mode)

    def analyze_inefficiencies(
        self, utterances: list[dict[str, Any]], *, use_semantic: bool = True
    ) -> dict[str, Any]:
        remote = self._post_hub(
            "/v1/analyze/inefficiency",
            {"utterances": utterances, "use_semantic": use_semantic},
        )
        if remote is not None:
            return remote
        return analyze_inefficiencies(utterances, use_semantic=use_semantic)

    def analyze_meeting(
        self, utterances: list[dict[str, Any]], *, mode: str = "hybrid"
    ) -> dict[str, Any]:
        remote = self._post_hub("/v1/analyze/meeting", {"utterances": utterances, "mode": mode})
        if remote is not None:
            return remote
        return analyze_meeting(utterances, mode=mode)

    def semantic_qa(
        self,
        question: str,
        corpus: list[dict[str, Any]],
        *,
        top_k: int = 5,
        min_score: float = 0.25,
        use_llm: bool = True,
    ) -> dict[str, Any]:
        remote = self._post_hub(
            "/v1/search/qa",
            {
                "question": question,
                "corpus": corpus,
                "top_k": top_k,
                "min_score": min_score,
                "use_llm": use_llm,
            },
        )
        if remote is not None:
            return remote
        return answer_with_citations(
            question, corpus, top_k=top_k, min_score=min_score, use_llm=use_llm
        )

    def pre_meeting_brief(
        self,
        *,
        project_name: str,
        unresolved_issues: list[dict[str, Any]],
        next_agenda: list[dict[str, Any]],
        overdue_tasks: list[dict[str, Any]],
        upcoming_tasks: list[dict[str, Any]] | None = None,
        use_llm: bool = False,
    ) -> dict[str, Any]:
        remote = self._post_hub(
            "/v1/brief/pre-meeting",
            {
                "project_name": project_name,
                "unresolved_issues": unresolved_issues,
                "next_agenda": next_agenda,
                "overdue_tasks": overdue_tasks,
                "upcoming_tasks": upcoming_tasks or [],
                "use_llm": use_llm,
            },
        )
        if remote is not None:
            return remote
        return build_pre_meeting_brief(
            project_name=project_name,
            unresolved_issues=unresolved_issues,
            next_agenda=next_agenda,
            overdue_tasks=overdue_tasks,
            upcoming_tasks=upcoming_tasks,
            use_llm=use_llm,
        )

    def draft_task_from_chat(
        self,
        message_text: str,
        *,
        existing_tasks: list[dict[str, Any]] | None = None,
        member_names: list[str] | None = None,
    ) -> dict[str, Any]:
        remote = self._post_hub(
            "/v1/draft/chat-to-task",
            {
                "message_text": message_text,
                "existing_tasks": existing_tasks or [],
                "member_names": member_names or [],
            },
        )
        if remote is not None:
            return remote
        return draft_task_from_chat(
            message_text,
            existing_tasks=existing_tasks,
            member_names=member_names,
        )
