"""회의 처리가 **어디까지 갔는지** 읽는다.

## 왜 필요한가

`pipeline/steps.py` 의 `RedisProgress` 는 처음부터 있었고, 그 docstring 은
이렇게 적혀 있었습니다.

    "Redis 해시에 진행률을 쓴다. **API가 SSE로 프런트에 흘린다.**"

그 API 가 없었습니다. 쓰기만 하고 **읽는 곳이 0곳**이었습니다 — 이
저장소가 반복해 당한 부류 그대로입니다 (감사 #8).

그동안 화면이 할 수 있는 말은 "처리 중입니다" 뿐이었습니다. 1시간 회의는
처리에 10분이 걸릴 수 있는데, 그 10분 동안 사람이 아는 것은 **아무것도
없습니다.** 멈춘 건지 도는 건지도 모릅니다.

## ⚠️ SSE 로 안 만든 이유

감사는 "SSE 엔드포인트가 존재하지 않는다" 고 적었지만, **SSE 는 이
저장소가 이미 거부한 방식**입니다. `src/demo/lobby.ts` 의 주석:

    "SSE·WebSocket 을 붙이면 서버에 상태가 생기고, 그건 이 화면 하나
     때문에 지불하기엔 비쌉니다. 3초 폴링이면 충분합니다."

로비는 이미 3초마다 폴링합니다. 그 요청에 진행률을 얹으면 새 연결도,
새 상태도 필요 없습니다. **읽기 엔드포인트 하나면 됩니다.**

## ⚠️ 없는 것을 0% 로 답하지 않는다

진행률이 없는 이유는 여럿입니다.

    아직 시작 안 함     처리 큐에 들어갔지만 첫 단계 전
    이미 끝남           TTL 24시간이 지났거나 처리가 완료됨
    Redis 가 없음       이 환경이 그렇습니다

셋 다 "0%" 로 답하면 사람은 **멈춰 있다**고 읽습니다. 그건 이 프로젝트가
가장 피하는 실패입니다 — 모르는 것을 아는 것처럼 답하는 것.
그래서 `None` 을 돌려주고, 문구는 회의 상태를 함께 봐서 정합니다.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_DEFAULT_LOCAL_REDIS = "redis://localhost:6379/0"
_CIRCUIT_OPEN_SECONDS = 30.0
_client_lock = threading.Lock()
_clients_by_url: dict[str, object] = {}
_circuit_open_until: dict[str, float] = {}

#: `pipeline/steps.py` 의 `RedisProgress` 가 쓰는 키. **두 곳이 같아야
#: 합니다** — 한쪽만 바꾸면 읽는 쪽이 조용히 빈 값을 받습니다.
KEY_TEMPLATE = "teamflow:meeting:{meeting_id}:progress"


@dataclass(frozen=True, slots=True)
class Progress:
    """파이프라인이 마지막으로 보고한 지점."""

    stage: str
    percent: int
    detail: str = ""


def progress_key(meeting_id: int) -> str:
    return KEY_TEMPLATE.format(meeting_id=meeting_id)


def parse_progress(raw: object) -> Progress | None:
    """Redis 해시 → `Progress`. **못 읽으면 `None`.**

    ⚠️ 값이 깨져 있어도 예외를 내지 않습니다. 진행률은 **보조 정보**라,
    이것 때문에 로비 화면 전체가 죽으면 안 됩니다. 못 읽으면 모르는
    것으로 답합니다.
    """
    if not isinstance(raw, dict) or not raw:
        return None

    stage = str(raw.get("stage") or "").strip()
    if not stage:
        # 단계 이름이 없으면 백분율만으로는 아무 뜻이 없습니다.
        return None

    try:
        percent = int(raw.get("percent") or 0)
    except (TypeError, ValueError):
        percent = 0

    # 100 을 넘거나 음수인 값을 그대로 보여주면 화면이 고장 나 보입니다.
    percent = max(0, min(percent, 100))
    return Progress(stage=stage, percent=percent, detail=str(raw.get("detail") or ""))


def mark_redis_failed(redis_url: str | None) -> None:
    """연결 실패 시 30초간 서킷을 열어 매 요청 1초 블로킹을 방지한다."""
    if not redis_url:
        return
    with _client_lock:
        _circuit_open_until[redis_url] = time.monotonic() + _CIRCUIT_OPEN_SECONDS


def is_redis_circuit_open(redis_url: str | None) -> bool:
    if not redis_url:
        return True
    with _client_lock:
        until = _circuit_open_until.get(redis_url, 0.0)
        return time.monotonic() < until


def _local_progress_path(meeting_id: int):
    from teamflow.config import get_settings

    root = get_settings().audio_storage_root / ".progress"
    return root / f"meeting_{meeting_id}.json"


def write_local_progress(
    meeting_id: int, stage: str, percent: int, detail: str = ""
) -> None:
    """Redis 가 없는 로컬 GPU 워커 모드에서 진행률을 원자적 JSON 파일로 기록한다."""
    import json

    try:
        path = _local_progress_path(meeting_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "stage": stage,
                    "percent": max(0, min(100, int(percent))),
                    "detail": detail,
                    "updated_at": time.time(),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        tmp.replace(path)
    except Exception:
        pass


def read_local_progress(meeting_id: int) -> Progress | None:
    import json

    try:
        path = _local_progress_path(meeting_id)
        if not path.is_file():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        updated_at = float(raw.get("updated_at") or 0.0)
        if updated_at > 0 and (time.time() - updated_at) > 86_400:
            return None
        return parse_progress(raw)
    except Exception:
        return None


def read_progress(client: object, meeting_id: int) -> Progress | None:
    """Redis 또는 로컬 진행 파일에서 읽는다. **없거나 못 읽으면 `None`.**"""
    if client is None:
        return read_local_progress(meeting_id)
    try:
        raw = client.hgetall(progress_key(meeting_id))  # type: ignore[attr-defined]
    except Exception as exc:  # 진행률 때문에 화면이 죽으면 안 된다
        redis_url = getattr(client, "_tf_redis_url", None)
        if isinstance(redis_url, str):
            mark_redis_failed(redis_url)
        logger.warning("meeting=%s 진행률을 읽지 못했습니다: %s", meeting_id, exc)
        return read_local_progress(meeting_id)
    parsed = parse_progress(raw)
    return parsed if parsed is not None else read_local_progress(meeting_id)


_client_cache: list[object] = []


def progress_client(redis_url: str | None) -> object | None:
    """진행률을 읽을 Redis 클라이언트. **없거나 서킷이 열려 있으면 `None`.**

    ⚠️ 여기서 예외를 던지면 안 됩니다. Redis 는 이 시스템의 **선택
    부품**입니다 — 없어도 회의는 열리고 녹음은 되고 기여도는 나옵니다.
    진행률만 못 보는 것이지, 그것 때문에 API 가 죽으면 안 됩니다.
    """
    if _client_cache:
        return _client_cache[0]
    cleaned = (redis_url or "").strip()
    if not cleaned:
        return None
    from teamflow.config import get_settings

    settings = get_settings()
    if cleaned == _DEFAULT_LOCAL_REDIS and not settings.redis_pubsub_enabled:
        # 기본 로컬 URL이면서 Pub/Sub 도 비활성인 환경(로컬 SQLite/테스트 등)에서는
        # 매 요청마다 죽은 localhost:6379 로 1초 TCP 타임아웃을 낭비하지 않는다.
        return None
    if is_redis_circuit_open(cleaned):
        return None
    with _client_lock:
        existing = _clients_by_url.get(cleaned)
        if existing is not None:
            return existing
        try:
            import redis as redis_lib

            client = redis_lib.Redis.from_url(
                cleaned,
                decode_responses=True,
                socket_connect_timeout=0.5,
                socket_timeout=0.5,
            )
            client._tf_redis_url = cleaned  # type: ignore[attr-defined]
        except Exception as exc:  # Redis 는 선택 부품이다
            _circuit_open_until[cleaned] = time.monotonic() + _CIRCUIT_OPEN_SECONDS
            logger.warning("진행률용 Redis 를 만들지 못했습니다: %s", exc)
            return None
        _clients_by_url[cleaned] = client
        return client


#: 단계 이름을 사람의 말로. **우리 용어를 화면에 내보내지 않습니다.**
#:
#: ⚠️ **`pipeline.Stage` 와 짝입니다** (결함 106). 예전에는 양방향으로
#: 어긋나 있었습니다.
#:
#:     옮길 말이 없는 단계   done · failed · validate  → 전부 "처리 중"
#:     죽은 라벨            diarize · persist         → 파이프라인에 없음
#:
#: `failed` 는 **일부러 안 넣습니다** — 실패는 진행 단계가 아니라 결과라,
#: `describe` 가 회의 상태를 먼저 보고 답합니다. 나머지는 전부 있어야
#: 하고 `test_repo_integrity` 가 그것을 지킵니다.
STAGE_TEXT: dict[str, str] = {
    "load": "녹음 파일을 읽는 중",
    "align": "트랙 시각을 맞추는 중",
    "transcribe": "말을 글로 옮기는 중",
    "analyze": "회의 내용을 정리하는 중",
    "validate": "결과를 검사하는 중",
    "done": "정리가 끝났습니다",
}


def describe(progress: Progress | None, *, meeting_status: str) -> str:
    """화면에 그대로 쓸 한 줄.

    ⚠️ 진행률이 없을 때 **회의 상태에 따라 다른 말을 합니다.** 사람이 할
    일이 다르기 때문입니다.

        처리 전/중 + 진행률 없음  → 아직 못 받았다. 기다리면 된다
        처리 끝    + 진행률 없음  → 끝난 것이다. 기다릴 필요 없다
    """
    # ⚠️ **실패는 진행률보다 먼저 봅니다** (결함 106).
    #
    # 파이프라인은 죽을 때도 진행률을 남깁니다(`stage="failed", percent=0`).
    # 진행률을 먼저 보면 그것이 이겨서, 이미 끝난 실패를 이렇게 말했습니다.
    #
    #     처리 중 · 0% — KeyError: 'samples'
    #
    # 팀은 **기다리기만 하고 다시 녹음하지 않습니다.** 그 회의의 기여는
    # 전원에게 영영 빕니다. 실패는 진행 단계가 아니라 **결과**입니다.
    if meeting_status == "failed":
        return "처리에 실패했습니다"

    if progress is not None:
        # 모르는 단계를 "처리 중" 으로 뭉개면 새 단계가 조용히 묻힙니다.
        # `Stage` 전수가 여기 있는지는 `test_repo_integrity` 가 지킵니다.
        stage = STAGE_TEXT.get(progress.stage, "처리 중")
        line = f"{stage} · {progress.percent}%"
        return f"{line} — {progress.detail}" if progress.detail else line

    # ⛔ **차례를 기다리는 것과 하고 있는 것은 다릅니다** (결함 325).
    #
    # 예전에는 `("queued", "processing")` 을 한 갈래로 묶어 둘 다 「처리
    # 중입니다」라고 했습니다. 그런데 `queued` 는 **줄에 서 있는 것**이고,
    # 워커가 안 돌면 **영영 시작되지 않습니다.** 그 상태에서 「처리 중」은
    # 일어나지 않는 일을 일어나고 있다고 말하는 것이고, 팀은 기다리기만
    # 하다가 「다시 처리하기」를 누를 생각을 못 합니다 — 결함 106 이
    # 「팀은 기다리기만 하고 다시 녹음하지 않습니다」로 적어 둔 바로 그
    # 실패 모양입니다.
    #
    # ⚠️ 바로 위 주석이 「모르는 것과 안 한 것은 다릅니다」라고 적어 두고도
    #    이 줄에서 그 둘을 뭉개고 있었습니다.
    if meeting_status == "queued":
        return "처리 차례를 기다리는 중입니다 — 아직 시작하지 않았습니다"
    if meeting_status == "processing":
        # ⚠️ "0%" 가 아닙니다. 모르는 것과 안 한 것은 다릅니다.
        return "처리 중입니다 — 진행 상황은 아직 알 수 없습니다"
    return ""
