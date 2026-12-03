"""Vercel Python ASGI 엔트리포인트.

Vercel 배포 시 `vercel.json` 이 API/WebSocket/Cron 요청을 이 모듈의 `app` 으로
라우팅한다. 로컬 `uvicorn teamflow.api.main:app` 경로에는 전혀 영향을 주지 않는다.
"""

from __future__ import annotations

import sys
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parents[1] / "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from teamflow.api.main import app  # noqa: E402

__all__ = ["app"]
