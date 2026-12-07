"""TeamFlow AI 배포·실환경 준비 상태 진단 스크립트.

사용법:
    # 개발/CI 환경 점검 (핵심 코드·빌드 산출물·마이그레이션 확인, 운영 시크릿은 WARN)
    .venv/Scripts/python.exe scripts/verify_release_readiness.py

    # 실서버(RTX 4090 / 운영 호스트) 배포 직전 엄격 점검 (운영 필수 설정 미비 시 종료코드 1)
    .venv/Scripts/python.exe scripts/verify_release_readiness.py --strict-prod

    # 기계 판독용 JSON 출력
    .venv/Scripts/python.exe scripts/verify_release_readiness.py --json
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

Status = Literal["PASS", "WARN", "FAIL"]


@dataclass(frozen=True, slots=True)
class CheckResult:
    category: str
    name: str
    status: Status
    detail: str


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _check_core_packages() -> list[CheckResult]:
    results: list[CheckResult] = []
    for mod in ("fastapi", "sqlalchemy", "alembic", "pydantic"):
        ok = _has_module(mod)
        results.append(
            CheckResult(
                category="python",
                name=f"core:{mod}",
                status="PASS" if ok else "FAIL",
                detail="설치됨" if ok else "미설치 — pip install -e '.[dev]' 필요",
            )
        )
    for mod, purpose in (
        ("faster_whisper", "실제 ASR(Whisper)"),
        ("pyannote.audio", "화자 분리/성문"),
        ("torch", "GPU/로컬 모델 추론"),
        ("transformers", "KLUE-RoBERTa 발화 분류"),
    ):
        ok = _has_module(mod)
        results.append(
            CheckResult(
                category="ml",
                name=f"optional:{mod}",
                status="PASS" if ok else "WARN",
                detail=f"{purpose} 사용 가능" if ok else f"{purpose} 미설치 (로컬/CPU 개발 환경)",
            )
        )
    return results


def _check_artifacts(repo_root: Path) -> list[CheckResult]:
    required = [
        repo_root / "frontend" / "public" / "home.js",
        repo_root / "frontend" / "public" / "lobby.js",
        repo_root / "frontend" / "public" / "review.js",
        repo_root / "frontend" / "public" / "chat.js",
        repo_root / "frontend" / "public" / "calendar.js",
        repo_root / "frontend" / "public" / "sw.js",
        repo_root / "frontend" / "public" / "theme-boot.min.js",
        repo_root / "frontend" / "electron-builder.yml",
        repo_root / "webapp" / "dist" / "index.html",
        repo_root / "webapp" / "dist" / "theme-boot.js",
    ]
    results: list[CheckResult] = []
    for path in required:
        rel = path.relative_to(repo_root).as_posix()
        exists = path.exists() and path.stat().st_size > 0
        results.append(
            CheckResult(
                category="build",
                name=rel,
                status="PASS" if exists else "FAIL",
                detail="빌드 산출물 존재" if exists else "없음 — 프런트/웹앱 빌드 필요",
            )
        )
    return results


def _check_alembic(repo_root: Path) -> list[CheckResult]:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    ini = repo_root / "alembic.ini"
    if not ini.exists():
        return [
            CheckResult(
                category="db",
                name="alembic:heads",
                status="FAIL",
                detail="alembic.ini 없음",
            )
        ]
    cfg = Config(str(ini))
    cfg.set_main_option("script_location", str(repo_root / "backend" / "migrations"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    if len(heads) == 1:
        return [
            CheckResult(
                category="db",
                name="alembic:heads",
                status="PASS",
                detail=f"단일 HEAD 확인 ({heads[0]})",
            )
        ]
    return [
        CheckResult(
            category="db",
            name="alembic:heads",
            status="FAIL",
            detail=f"HEAD 개수 이상 ({len(heads)}개: {heads})",
        )
    ]


def _check_settings(*, strict_prod: bool) -> list[CheckResult]:
    from teamflow.config import get_settings

    settings = get_settings()
    bad_status: Status = "FAIL" if strict_prod else "WARN"
    results: list[CheckResult] = []

    def add(name: str, ok: bool, ok_msg: str, bad_msg: str) -> None:
        results.append(
            CheckResult(
                category="config",
                name=name,
                status="PASS" if ok else bad_status,
                detail=ok_msg if ok else bad_msg,
            )
        )

    def non_empty(value: str | None) -> bool:
        return bool(value and value.strip())

    add(
        "debug_disabled",
        not settings.debug,
        "DEBUG=false",
        "DEBUG=true — 운영 배포 전 false 로 전환 필요",
    )
    add(
        "database_postgres",
        not settings.database_url.startswith("sqlite"),
        "PostgreSQL 설정됨",
        "SQLite 사용 중 — 운영 배포에서는 PostgreSQL 권장",
    )
    add(
        "audio_encryption_secret",
        non_empty(settings.audio_encryption_secret),
        "오디오 암호화 키 설정됨",
        "AUDIO_ENCRYPTION_SECRET 미설정",
    )
    results.append(
        CheckResult(
            category="config",
            name="github_webhook_secret",
            status=(
                "PASS"
                if non_empty(settings.github_webhook_secret)
                else (
                    bad_status
                    if non_empty(settings.github_app_id)
                    else "WARN"
                )
            ),
            detail=(
                "GitHub Webhook 시크릿 설정됨"
                if non_empty(settings.github_webhook_secret)
                else (
                    "GITHUB_APP_ID 가 설정되었으나 GITHUB_WEBHOOK_SECRET 미설정"
                    if non_empty(settings.github_app_id)
                    else "GITHUB_WEBHOOK_SECRET 미설정 (GitHub UI 비활성 환경에서는 선택 항목)"
                )
            ),
        )
    )
    add(
        "cron_secret",
        non_empty(settings.cron_secret),
        "CRON_SECRET 설정됨 (내부 유지보수 크론 보호)",
        "CRON_SECRET 미설정 (/api/internal/cron/maintenance 비활성화)",
    )
    if settings.storage_backend == "vercel_blob":
        add(
            "storage_backend",
            non_empty(settings.blob_read_write_token),
            "Vercel Blob 스토리지 토큰 설정됨",
            "STORAGE_BACKEND=vercel_blob 이지만 BLOB_READ_WRITE_TOKEN 미설정",
        )
    else:
        results.append(
            CheckResult(
                category="config",
                name="storage_backend",
                status="PASS",
                detail=f"스토리지 백엔드: {settings.storage_backend} (클라우드 서버리스 배포 시 vercel_blob 권장)",
            )
        )
    if settings.redis_pubsub_enabled:
        redis_ok = non_empty(settings.redis_url) and (
            not strict_prod or "localhost" not in settings.redis_url
        )
        add(
            "redis_pubsub",
            redis_ok,
            "Redis Pub/Sub 활성화됨 (멀티 인스턴스 실시간 중계·분산 레이트 리밋)",
            "REDIS_PUBSUB_ENABLED=true 이지만 운영 REDIS_URL 미설정",
        )
    else:
        results.append(
            CheckResult(
                category="config",
                name="redis_pubsub",
                status="WARN",
                detail="인메모리 브로커 사용 중 (멀티 인스턴스 클라우드 배포 시 REDIS_PUBSUB_ENABLED=true 권장)",
            )
        )
    add(
        "google_oauth",
        non_empty(settings.google_client_id) and non_empty(settings.google_client_secret),
        "Google OAuth 클라이언트 설정됨",
        "GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET 미설정",
    )
    add(
        "smtp_mail",
        non_empty(settings.smtp_host) and non_empty(settings.smtp_from),
        f"SMTP 설정됨 ({settings.smtp_host}:{settings.smtp_port})",
        "SMTP_HOST / SMTP_FROM 미설정 (이메일 초대는 503 으로 정직하게 안내됨)",
    )
    asr_ok = settings.asr_backend != "fake" and (
        settings.asr_backend not in {"groq", "openai_api"}
        or non_empty(settings.asr_api_key)
    )
    add(
        "asr_backend_real",
        asr_ok,
        f"ASR 백엔드: {settings.asr_backend}",
        "ASR_BACKEND=fake 또는 클라우드 API 키(ASR_API_KEY) 미설정 (실배포 시 groq/openai_api 또는 로컬 GPU 모델 필요)",
    )
    llm_ok = settings.llm_backend != "fake" and (
        settings.llm_backend not in {"openai", "vercel_gateway"}
        or non_empty(settings.resolved_llm_api_key())
    )
    add(
        "llm_backend_real",
        llm_ok,
        f"LLM 백엔드: {settings.llm_backend}",
        "LLM_BACKEND=fake 또는 클라우드 API 키(LLM_API_KEY) 미설정 (실배포 시 openai/vercel_gateway 또는 vLLM/llamacpp 필요)",
    )
    return results


def _check_binaries() -> list[CheckResult]:
    results: list[CheckResult] = []
    for cmd, desc in (
        ("ffmpeg", "오디오/WebM 디코딩"),
        ("docker", "Postgres/Redis/vLLM 컨테이너"),
        ("cloudflared", "Cloudflare Tunnel 외부 노출"),
        ("nvidia-smi", "NVIDIA GPU/CUDA"),
    ):
        found = shutil.which(cmd)
        results.append(
            CheckResult(
                category="runtime",
                name=f"bin:{cmd}",
                status="PASS" if found else "WARN",
                detail=f"{desc} 사용 가능 ({found})" if found else f"{desc} 미설치",
            )
        )
    return results


def run_checks(*, strict_prod: bool = False, repo_root: Path | None = None) -> dict[str, Any]:
    root = repo_root or REPO_ROOT
    checks = [
        *_check_core_packages(),
        *_check_artifacts(root),
        *_check_alembic(root),
        *_check_settings(strict_prod=strict_prod),
        *_check_binaries(),
    ]
    counts = {
        "PASS": sum(1 for c in checks if c.status == "PASS"),
        "WARN": sum(1 for c in checks if c.status == "WARN"),
        "FAIL": sum(1 for c in checks if c.status == "FAIL"),
    }
    return {
        "strict_prod": strict_prod,
        "ready": counts["FAIL"] == 0,
        "counts": counts,
        "checks": [asdict(c) for c in checks],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TeamFlow AI 릴리스 준비 상태 진단")
    parser.add_argument(
        "--strict-prod",
        action="store_true",
        help="운영 필수 시크릿·DB·실제 AI 백엔드 미설정 시 FAIL 처리",
    )
    parser.add_argument("--json", action="store_true", help="JSON 형식으로 출력")
    args = parser.parse_args(argv)

    report = run_checks(strict_prod=args.strict_prod)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for item in report["checks"]:
            mark = {"PASS": "[PASS]", "WARN": "[WARN]", "FAIL": "[FAIL]"}[item["status"]]
            print(f"{mark} ({item['category']}) {item['name']}: {item['detail']}")
        c = report["counts"]
        print(f"\n요약: PASS {c['PASS']} · WARN {c['WARN']} · FAIL {c['FAIL']}")
    return 0 if report["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
