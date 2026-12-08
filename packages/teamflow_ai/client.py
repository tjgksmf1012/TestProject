"""공유 로컬 GPU AI 허브 클라이언트 (`http://127.0.0.1:8830` + 안전한 폴백).

실사용 TeamFlow(:8811)와 AI Showcase(:8820)가 동일 인터페이스로 호출한다:
  - 공유 `httpx.Client` 커넥션 풀 + `connect=2.0s` 분리 타임아웃으로 빠른 장애 감지.
  - 4xx/5xx/타임아웃 오류는 인프로세스 GPU 폴백 대신 즉시 전파해 이중 지연·VRAM 중복 적재를 막는다.
  - 허브 미연결(`ConnectError`) 시에만 서킷 브레이커(15초)로 인프로세스 폴백하며,
    `AI_HUB_REQUIRED=1` 운영 모드에서는 인프로세스 GPU 적재를 금지한다.
"""

from __future__ import annotations

import atexit
import contextlib
import logging
import os
import threading
import time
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

_POOL_LOCK = threading.Lock()
_SHARED_CLIENTS: dict[str, httpx.Client] = {}
_HUB_DOWN_UNTIL: dict[str, float] = {}
_CIRCUIT_COOLDOWN_SEC = 15.0


def _close_shared_clients() -> None:
    with _POOL_LOCK:
        for client in _SHARED_CLIENTS.values():
            with contextlib.suppress(Exception):
                client.close()
        _SHARED_CLIENTS.clear()


atexit.register(_close_shared_clients)


def _get_shared_client(base_url: str) -> httpx.Client:
    with _POOL_LOCK:
        client = _SHARED_CLIENTS.get(base_url)
        if client is None or client.is_closed:
            client = httpx.Client(
                base_url=base_url,
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
            )
            _SHARED_CLIENTS[base_url] = client
        return client


def _hub_headers() -> dict[str, str]:
    token = (os.environ.get("AI_HUB_TOKEN") or "").strip()
    return {"X-AI-Hub-Token": token} if token else {}


def _is_hub_required() -> bool:
    return os.environ.get("AI_HUB_REQUIRED", "").strip().lower() in {"1", "true", "yes"}


def _is_circuit_open(base_url: str) -> bool:
    return time.monotonic() < _HUB_DOWN_UNTIL.get(base_url, 0.0)


def _trip_circuit(base_url: str) -> None:
    _HUB_DOWN_UNTIL[base_url] = time.monotonic() + _CIRCUIT_COOLDOWN_SEC


def _reset_circuit(base_url: str) -> None:
    _HUB_DOWN_UNTIL.pop(base_url, None)


class AiHubError(RuntimeError):
    """공유 AI 허브 HTTP 오류(4xx/5xx/타임아웃) 전파용 예외."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


class LocalAiHubClient:
    """로컬 AI 허브 HTTP 클라이언트 + 안전한 장애 격리 폴백."""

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

    def ws_url(self, path: str = "/v1/ws/live-caption") -> str:
        """허브의 WebSocket 엔드포인트 URL 을 반환한다."""
        if self.base_url.startswith("https://"):
            return "wss://" + self.base_url[len("https://") :] + path
        if self.base_url.startswith("http://"):
            return "ws://" + self.base_url[len("http://") :] + path
        return f"ws://{self.base_url}{path}"

    def ws_headers(self) -> dict[str, str]:
        return _hub_headers()

    def _raise_for_hub_response(self, resp: httpx.Response) -> None:
        if resp.status_code < 400:
            return
        detail = ""
        try:
            body = resp.json()
            if isinstance(body, dict) and body.get("detail"):
                detail = str(body["detail"])
        except Exception:
            detail = resp.text[:200]
        raise AiHubError(
            detail or f"AI 허브 오류 (HTTP {resp.status_code})",
            status_code=resp.status_code,
        )

    def _post_hub(self, path: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        if self.prefer_inprocess:
            return None
        if _is_circuit_open(self.base_url):
            if _is_hub_required():
                raise AiHubError("공유 AI 허브(:8830)에 연결할 수 없습니다", status_code=503)
            return None
        try:
            client = _get_shared_client(self.base_url)
            resp = client.post(
                path,
                json=payload,
                headers=_hub_headers(),
                timeout=httpx.Timeout(connect=2.0, read=self.timeout, write=30.0, pool=5.0),
            )
            _reset_circuit(self.base_url)
            self._raise_for_hub_response(resp)
            return resp.json()
        except AiHubError:
            raise
        except httpx.TimeoutException as exc:
            # 추론 타임아웃 시 인프로세스 GPU 중복 적재를 금지하고 즉시 전파
            raise AiHubError(
                f"공유 AI 허브 응답 지연({self.timeout:.0f}초 초과): 잠시 후 다시 시도해 주세요",
                status_code=504,
            ) from exc
        except httpx.ConnectError as exc:
            _trip_circuit(self.base_url)
            if _is_hub_required():
                raise AiHubError(
                    "공유 AI 허브(:8830)에 연결할 수 없습니다", status_code=503
                ) from exc
            logger.debug("AI Hub(%s%s) 미연결, 인프로세스 폴백: %s", self.base_url, path, exc)
            return None

    def _get_hub(
        self, path: str, *, read_timeout: float = 5.0
    ) -> tuple[dict[str, Any] | None, str]:
        if self.prefer_inprocess:
            return None, "inprocess"
        if _is_circuit_open(self.base_url):
            return None, "offline"
        try:
            client = _get_shared_client(self.base_url)
            resp = client.get(
                path,
                headers=_hub_headers(),
                timeout=httpx.Timeout(connect=1.5, read=read_timeout, write=5.0, pool=2.0),
            )
            _reset_circuit(self.base_url)
            self._raise_for_hub_response(resp)
            return resp.json(), "connected"
        except httpx.TimeoutException:
            return None, "busy"
        except httpx.ConnectError:
            _trip_circuit(self.base_url)
            return None, "offline"
        except Exception:
            return None, "offline"

    def gpu_status(self) -> dict[str, Any]:
        remote, state = self._get_hub("/v1/gpu/status", read_timeout=3.0)
        if remote is not None:
            remote["via_hub"] = True
            remote["hub_status"] = "connected"
            return remote
        return {
            **registry.status(),
            "supported_languages": SUPPORTED_LANGUAGES,
            "default_live_asr_model": DEFAULT_LIVE_ASR_MODEL,
            "via_hub": state == "busy",
            "hub_status": state,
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
        if not self.prefer_inprocess and not _is_circuit_open(self.base_url):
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
                client = _get_shared_client(self.base_url)
                resp = client.post(
                    "/v1/stt/file",
                    files=files,
                    data=form,
                    headers=_hub_headers(),
                    timeout=httpx.Timeout(
                        connect=2.0, read=max(self.timeout, 300.0), write=60.0, pool=5.0
                    ),
                )
                _reset_circuit(self.base_url)
                self._raise_for_hub_response(resp)
                return resp.json()
            except AiHubError:
                raise
            except httpx.TimeoutException as exc:
                raise AiHubError("파일 전사 AI 허브 응답 시간 초과", status_code=504) from exc
            except httpx.ConnectError as exc:
                _trip_circuit(self.base_url)
                if _is_hub_required():
                    raise AiHubError(
                        "공유 AI 허브(:8830)에 연결할 수 없습니다", status_code=503
                    ) from exc
                logger.debug("AI Hub 파일 전사 미연결 폴백: %s", exc)
        elif not self.prefer_inprocess and _is_hub_required():
            raise AiHubError("공유 AI 허브(:8830)에 연결할 수 없습니다", status_code=503)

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
        min_score: float | None = None,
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
        # 규칙 합성(use_llm=False)은 GPU 불필요하므로 불필요한 Hub HTTP 왕복을 생략한다.
        if not use_llm:
            return build_pre_meeting_brief(
                project_name=project_name,
                unresolved_issues=unresolved_issues,
                next_agenda=next_agenda,
                overdue_tasks=overdue_tasks,
                upcoming_tasks=upcoming_tasks,
                use_llm=False,
            )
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
