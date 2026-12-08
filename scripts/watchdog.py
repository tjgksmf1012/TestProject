#!/usr/bin/env python3
"""TeamFlow AI - 자동 복구 및 항시 가동 워치독(Watchdog).

기능:
1. 공유 RTX 4090 AI 허브(:8830), 실사용 백엔드(:8811), 선택적 Showcase(:8820),
   Cloudflare Tunnel 및 로컬 워커 상시 감시
2. 자식별 지수 백오프(2s -> 60s, 120s 안정화 시 초기화) + 서킷 브레이커 자동 복구
3. :8811 / :8830 / :8820 응답 지연·교착(Deadlock/Hang) 감지 시 자동 재기동
4. Windows Job Object + 단일 인스턴스 잠금(data/.watchdog.lock) + SIGBREAK/finally 정리
5. 기동 시 data/teamflow.db Alembic HEAD 자동 동기화 및 운영 보안(ENVIRONMENT/암호화키) 검증
"""

from __future__ import annotations

import argparse
import datetime
import logging
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from contextlib import suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path

# UTF-8 출력 보장
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parents[1]
VENV_PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
if not VENV_PYTHON.exists():
    VENV_PYTHON = ROOT / ".venv" / "bin" / "python"

# 색상 토큰
C_RESET = "\033[0m"
C_BOLD = "\033[1m"
C_GREEN = "\033[32m"
C_YELLOW = "\033[33m"
C_RED = "\033[31m"
C_CYAN = "\033[36m"
C_GRAY = "\033[90m"

_file_logger: logging.Logger | None = None


def _init_file_logger(log_dir: Path) -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    lg = logging.getLogger("teamflow.watchdog")
    lg.setLevel(logging.INFO)
    lg.propagate = False
    if not lg.handlers:
        handler = RotatingFileHandler(
            log_dir / "watchdog.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        lg.addHandler(handler)
    return lg


def log(level: str, msg: str) -> None:
    now = datetime.datetime.now().strftime("%H:%M:%S")
    color = (
        C_GREEN
        if level == "OK"
        else (C_YELLOW if level == "WARN" else (C_RED if level == "ERR" else C_CYAN))
    )
    print(f"{C_GRAY}[{now}]{C_RESET} {color}[{level}]{C_RESET} {msg}", flush=True)
    if _file_logger is not None:
        if level == "ERR":
            _file_logger.error("%s", msg)
        elif level == "WARN":
            _file_logger.warning("%s", msg)
        else:
            _file_logger.info("%s", msg)


def _read_dotenv_defaults(dotenv_path: Path) -> dict[str, str]:
    """`.env` 에서 키/값을 읽어 기본 환경값(현재 os.environ 미설정 항목)으로 제공한다."""
    values: dict[str, str] = {}
    if not dotenv_path.is_file():
        return values
    for raw_line in dotenv_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


def _acquire_instance_lock(lock_path: Path):
    """단일 워치독 인스턴스 잠금 (`data/.watchdog.lock`, QA-P1-17)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    try:
        handle.seek(0)
        if not handle.read(1):
            handle.write(b"1")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise RuntimeError(
            f"이미 다른 TeamFlow 워치독이 실행 중입니다 ({lock_path}). "
            "기존 워치독을 종료한 뒤 다시 시작해 주세요."
        ) from exc
    return handle


def _release_instance_lock(handle) -> None:
    if handle is None:
        return
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        with suppress(OSError):
            handle.close()


def find_port_owner(port: int = 8811) -> tuple[int, str] | None:
    """포트를 점유 중인 프로세스 ID와 이름을 찾습니다 (Windows 및 POSIX 지원)."""
    if os.name == "nt":
        try:
            out = subprocess.check_output(
                ["netstat", "-ano", "-p", "tcp"], text=True, stderr=subprocess.DEVNULL
            )
            for line in out.splitlines():
                parts = line.strip().split()
                if len(parts) >= 5 and parts[1].endswith(f":{port}") and parts[3] == "LISTENING":
                    pid = int(parts[4])
                    try:
                        p_info = subprocess.check_output(
                            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                            text=True,
                            stderr=subprocess.DEVNULL,
                        )
                        p_name = p_info.split(",")[0].replace('"', "").strip()
                    except Exception:
                        p_name = "unknown"
                    return pid, p_name
        except Exception:
            pass
    return None


def free_port(port: int = 8811, force: bool = False) -> None:
    """포트 점유 상태를 확인하고, 충돌 시 원인 프로세스와 조치 방법을 안내합니다."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
        if connection.connect_ex(("127.0.0.1", port)) != 0:
            return

    owner = find_port_owner(port)
    if owner:
        pid, name = owner
        if force and name.lower() in ("python.exe", "pythonw.exe", "uvicorn.exe"):
            log("WARN", f"포트 {port} 점유 프로세스(PID: {pid}, {name}) 정리 중...")
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False
            )
            time.sleep(1.5)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as check_conn:
                if check_conn.connect_ex(("127.0.0.1", port)) != 0:
                    log("OK", f"포트 {port}가 성공적으로 확보되었습니다.")
                    return
        msg = (
            f"포트 {port}가 이미 사용 중입니다.\n"
            f" * 점유 프로세스: {name} (PID: {pid})\n"
            f" * Windows 작업 스케줄러(TeamFlow-Server)가 백그라운드에서 실행 중일 수 있습니다.\n"
            f" * 조치 방법:\n"
            f"   - 백그라운드 작업 중지: Stop-ScheduledTask -TaskName 'TeamFlow-Server'\n"
            f"   - 또는 기존 프로세스 정리 후 시작: python scripts/watchdog.py --force"
        )
    else:
        msg = f"포트 {port}가 사용 중입니다. 기존 서버를 확인해 주세요."
    raise RuntimeError(msg)


def check_health(url: str = "http://127.0.0.1:8811/health", timeout: float = 4.0) -> bool:
    """서버가 정상 응답하는지 확인합니다."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "TeamFlowWatchdog/2.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def stop_process(proc: subprocess.Popen) -> None:
    """Windows venv 실행기가 만든 실제 Python 자식도 함께 종료합니다."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            capture_output=True,
            check=False,
        )
    else:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def compute_backoff_seconds(failures: int, *, base: float = 2.0, maximum: float = 60.0) -> float:
    """연속 실패 횟수에 따른 지수 백오프(2s -> 60s) 대기 시간을 계산한다 (QA-P1-16)."""
    if failures <= 0:
        return 0.0
    return min(maximum, base * (2 ** min(failures - 1, 6)))


class SupervisedProcess:
    """자식 프로세스 수명·지수 백오프·헬스체크 상태 관리."""

    def __init__(
        self,
        *,
        name: str,
        starter: Callable[[], subprocess.Popen],
        health_url: str | None = None,
        max_health_failures: int = 3,
        stable_reset_sec: float = 120.0,
        circuit_threshold: int = 8,
        circuit_cooldown_sec: float = 60.0,
    ) -> None:
        self.name = name
        self.starter = starter
        self.health_url = health_url
        self.max_health_failures = max_health_failures
        self.stable_reset_sec = stable_reset_sec
        self.circuit_threshold = circuit_threshold
        self.circuit_cooldown_sec = circuit_cooldown_sec
        self.proc: subprocess.Popen | None = None
        self.started_at: float = 0.0
        self.consecutive_crashes: int = 0
        self.next_restart_at: float = 0.0
        self.health_failures: int = 0

    def start(self) -> None:
        self.proc = self.starter()
        self.started_at = time.monotonic()
        self.health_failures = 0
        self.next_restart_at = 0.0

    def tick_alive(self, now: float) -> None:
        if self.proc is not None and self.proc.poll() is None:
            if self.consecutive_crashes > 0 and (now - self.started_at) >= self.stable_reset_sec:
                log(
                    "OK",
                    f"{self.name} 안정 가동({int(self.stable_reset_sec)}초) — 백오프 초기화",
                )
                self.consecutive_crashes = 0
            return

        if self.next_restart_at == 0.0:
            code = self.proc.poll() if self.proc is not None else "None"
            self.consecutive_crashes += 1
            if self.consecutive_crashes >= self.circuit_threshold:
                delay = self.circuit_cooldown_sec
                log(
                    "ERR",
                    f"{self.name} 반복 충돌({self.consecutive_crashes}회, 코드 {code}) — "
                    f"서킷 브레이커 작동({int(delay)}초 대기 후 재시도)",
                )
            else:
                delay = compute_backoff_seconds(self.consecutive_crashes)
                log(
                    "ERR",
                    f"{self.name} 종료 감지(코드 {code}, 연속 {self.consecutive_crashes}회) — "
                    f"{int(delay)}초 후 재기동 예약",
                )
            self.next_restart_at = now + delay
            return

        if now >= self.next_restart_at:
            log("WARN", f"{self.name} 자동 재기동 실행...")
            self.start()

    def tick_health(self) -> None:
        if not self.health_url or self.proc is None or self.proc.poll() is not None:
            return
        if check_health(self.health_url):
            self.health_failures = 0
            return
        self.health_failures += 1
        log(
            "WARN",
            f"{self.name} 무응답 감지 ({self.health_failures}/{self.max_health_failures} 회)",
        )
        if self.health_failures >= self.max_health_failures:
            log("ERR", f"{self.name} 연속 무응답(Freeze/Deadlock) — 강제 재시작합니다.")
            with suppress(Exception):
                stop_process(self.proc)
            self.consecutive_crashes += 1
            self.start()


def ensure_alembic_head(env: dict[str, str]) -> None:
    """기동 전 data/teamflow.db 스키마를 Alembic HEAD 로 동기화한다 (QA-P0-10)."""
    log("OK", "운영 DB Alembic 마이그레이션(head) 점검 중...")
    proc = subprocess.run(
        [str(VENV_PYTHON), "-X", "utf8", "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Alembic 마이그레이션 실패 (exit {proc.returncode}): {err_msg}")
    log("OK", "운영 DB Alembic HEAD 동기화 완료")


def build_showcase_env(base_env: dict[str, str]) -> dict[str, str]:
    """Showcase(:8820) 서브프로세스가 실사용 DB 변수를 상속받지 못하게 격리한다 (QA-P3-05)."""
    sc_env = base_env.copy()
    sc_env.pop("DATABASE_URL", None)
    sc_env.pop("TEAMFLOW_DB_URL", None)
    sc_env.pop("AUDIO_STORAGE_ROOT", None)
    sc_env.pop("AUDIO_ENCRYPTION_SECRET", None)
    sc_env.setdefault("AI_HUB_REQUIRED", "0")
    return sc_env


def main() -> None:
    global _file_logger
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-tunnel", action="store_true", help="로컬 서버와 워커만 실행")
    parser.add_argument(
        "--managed-windows", action="store_true", help="Windows 운영 예약 작업 모드"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="기존 TeamFlow 프로세스가 포트를 점유 중인 경우 강제 종료 후 시작",
    )
    parser.add_argument("--with-github", action="store_true", help="GitHub 연동 워커 강제 활성화")
    parser.add_argument(
        "--with-showcase", action="store_true", help="독립 AI Showcase Studio(:8820) 동시 기동"
    )
    parser.add_argument(
        "--exhibition",
        action="store_true",
        help="무인 전시장 키오스크 모드(AI Showcase 기동 + 핵심 모델 예열 + 모델 해제 보호)",
    )
    parser.add_argument(
        "--no-ai-hub", action="store_true", help="공유 로컬 GPU AI 허브(:8830) 비활성화"
    )
    parser.add_argument(
        "--allow-unencrypted-dev",
        action="store_true",
        help="로컬 개발 전용: AUDIO_ENCRYPTION_SECRET 미설정 상태 허용",
    )
    args = parser.parse_args()
    if args.exhibition:
        args.with_showcase = True

    data_dir = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    _file_logger = _init_file_logger(data_dir / "logs")
    prod_db = data_dir / "teamflow.db"

    # Windows 환경에서는 항상 Job Object 활성화 (고아 프로세스 차단, QA-P1-17)
    if os.name == "nt":
        try:
            scripts_dir = str(Path(__file__).resolve().parent)
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            from run_windows_watchdog import contain_process_tree

            contain_process_tree()
        except Exception as exc:
            log("WARN", f"Windows Job Object 설정 건너뜀: {exc}")

    if args.managed_windows and not prod_db.is_file():
        parser.exit(78, "운영 DB(data/teamflow.db)를 찾지 못했습니다. 저장 위치를 확인해 주세요.\n")

    lock_handle = _acquire_instance_lock(data_dir / ".watchdog.lock")

    bar = "=" * 67
    print(f"\n{C_BOLD}{C_CYAN}{bar}{C_RESET}")
    print(f"{C_BOLD}{C_CYAN}    TeamFlow AI - RTX 4090 로컬 무중단 서버 워치독(Watchdog){C_RESET}")
    print(f"{C_BOLD}{C_CYAN}{bar}{C_RESET}")
    print(f" * 실사용 웹앱 (외부)    : {C_BOLD}https://teamflow-ai.stream/app{C_RESET}")
    print(" * 실사용 웹앱 (로컬)    : http://127.0.0.1:8811/app")
    if not args.no_ai_hub:
        print(" * 공유 GPU AI 허브      : http://127.0.0.1:8830/health")
    if args.with_showcase:
        print(f" * AI Showcase (외부)    : {C_BOLD}https://demo.teamflow-ai.stream{C_RESET}")
        print(f" * AI Showcase (로컬)    : {C_BOLD}http://127.0.0.1:8820{C_RESET}")
    print(" * 상태 정책             : 지수 백오프 + 헬스체크 자동 복구")
    print(f"{C_GRAY}종료하려면 Ctrl+C 를 누르세요.{C_RESET}\n")

    # .env 기본값 병합 (os.environ 우선)
    env = _read_dotenv_defaults(ROOT / ".env")
    env.update(os.environ)

    # 외부 터널 노출 시 운영 보안 모드 강제 (QA-P0-09)
    if not args.no_tunnel:
        env["ENVIRONMENT"] = "production"
    else:
        env.setdefault("ENVIRONMENT", "development")

    env["DATABASE_URL"] = f"sqlite:///{prod_db.as_posix()}"
    env["TEAMFLOW_DB_URL"] = env["DATABASE_URL"]
    env["PYTHONPATH"] = os.pathsep.join([".", "packages", "backend"])
    env["PYTHONUTF8"] = "1"
    env["DEBUG"] = "false"
    env["LOCAL_PROCESSING"] = "true"
    env["TRUST_CF_PROXY"] = "1"
    env.setdefault("AI_HUB_URL", "http://127.0.0.1:8830")
    # 공유 GPU AI 허브(:8830)가 활성화된 경우, 백엔드·워커가 같은 GPU에
    # Qwen/ASR 모델을 중복 적재해 VRAM(24GB)을 고갈시키지 않도록 ai_hub로 일원화한다.
    if not args.no_ai_hub and env.get("TEAMFLOW_FORCE_INPROCESS_GPU", "").strip() != "1":
        cur_asr = env.get("ASR_BACKEND", "").strip().lower()
        if cur_asr in ("", "qwen3", "real"):
            env["ASR_BACKEND"] = "ai_hub"
            env["ASR_MODEL"] = env.get("LIVE_ASR_MODEL", "large-v3-turbo")
        cur_llm = env.get("LLM_BACKEND", "").strip().lower()
        if cur_llm in ("", "transformers"):
            env["LLM_BACKEND"] = "ai_hub"
        env.setdefault("AI_HUB_TIMEOUT_SEC", "300")
        log(
            "OK",
            f"공유 GPU 허브(:8830) 일원화 활성화 "
            f"(ASR_BACKEND={env.get('ASR_BACKEND')}, LLM_BACKEND={env.get('LLM_BACKEND')})",
        )
    if args.with_showcase:
        env.setdefault("AI_HUB_PREWARM", "1")
        env.setdefault("AI_HUB_EXHIBITION_TTL_SEC", "3600")
    if args.exhibition:
        env.setdefault("SHOWCASE_KIOSK_DEFAULT", "1")
        env.setdefault("SHOWCASE_ALLOW_GPU_UNLOAD", "0")
    default_audio_root = data_dir / "audio_storage"
    default_audio_root.mkdir(parents=True, exist_ok=True)
    env.setdefault("AUDIO_STORAGE_ROOT", str(default_audio_root))

    is_prod = env.get("ENVIRONMENT", "").strip().lower() == "production"
    has_enc_secret = bool(env.get("AUDIO_ENCRYPTION_SECRET", "").strip())
    if is_prod and not has_enc_secret:
        if args.allow_unencrypted_dev:
            log("WARN", "AUDIO_ENCRYPTION_SECRET 미설정 상태로 기동 (--allow-unencrypted-dev)")
        else:
            _release_instance_lock(lock_handle)
            raise RuntimeError(
                "운영 모드(ENVIRONMENT=production)에서 AUDIO_ENCRYPTION_SECRET 이 비어 있습니다. "
                ".env 에 32바이트 이상 랜덤 키를 설정해 주세요."
            )

    supervisors: list[SupervisedProcess] = []
    shutting_down = False

    def shutdown(signum=None, frame=None, *, exit_process: bool = True) -> None:
        nonlocal shutting_down
        if shutting_down:
            return
        shutting_down = True
        print(
            f"\n{C_YELLOW}[!] 워치독 종료 신호를 수신했습니다. "
            f"프로세스들을 안전하게 정리합니다...{C_RESET}"
        )
        for sup in reversed(supervisors):
            if sup.proc is not None and sup.proc.poll() is None:
                stop_process(sup.proc)
        _release_instance_lock(lock_handle)
        log("OK", "모든 서비스가 안전하게 종료되었습니다.")
        if exit_process:
            sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, shutdown)

    try:
        free_port(8811, force=args.force)
        if not args.no_ai_hub:
            free_port(8830, force=args.force)
        if args.with_showcase:
            free_port(8820, force=args.force)

        # 깨끗한 운영 DB 생성 (demo.db 자동 복사 금지 — QA-P0-10)
        if not prod_db.exists():
            log("WARN", "data/teamflow.db 가 없어 깨끗한 초기 워크스페이스를 생성합니다...")
            subprocess.run(
                [str(VENV_PYTHON), "-X", "utf8", "scripts/init_clean_db.py"],
                cwd=ROOT,
                env=env,
                check=True,
            )

        ensure_alembic_head(env)
        showcase_env = build_showcase_env(env)

        def start_ai_hub() -> subprocess.Popen:
            log("OK", "공유 RTX 4090 AI 추론 허브(:8830) 시작 중...")
            cmd = [
                str(VENV_PYTHON),
                "-X",
                "utf8",
                "-m",
                "uvicorn",
                "teamflow_ai.hub_server:app",
                "--host",
                "127.0.0.1",
                "--port",
                "8830",
            ]
            proc = subprocess.Popen(cmd, cwd=ROOT, env=env)
            log("OK", f"공유 GPU AI 허브 기동 완료 (PID: {proc.pid})")
            return proc

        def start_backend() -> subprocess.Popen:
            log("OK", "TeamFlow 실사용 백엔드(:8811) 시작 중...")
            cmd = [
                str(VENV_PYTHON),
                "-X",
                "utf8",
                "-m",
                "uvicorn",
                "teamflow.api.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                "8811",
            ]
            proc = subprocess.Popen(cmd, cwd=ROOT, env=env)
            log("OK", f"TeamFlow 백엔드 기동 완료 (PID: {proc.pid})")
            return proc

        def start_showcase() -> subprocess.Popen:
            log("OK", "독립형 AI Showcase Studio(:8820) 시작 중...")
            cmd = [
                str(VENV_PYTHON),
                "-X",
                "utf8",
                "-m",
                "uvicorn",
                "showcase.backend.app:app",
                "--host",
                "127.0.0.1",
                "--port",
                "8820",
            ]
            proc = subprocess.Popen(cmd, cwd=ROOT, env=showcase_env)
            log("OK", f"AI Showcase Studio 기동 완료 (PID: {proc.pid})")
            return proc

        def start_tunnel() -> subprocess.Popen:
            log("OK", "Cloudflare Tunnel(https://teamflow-ai.stream) 시작 중...")
            cmd = ["cloudflared", "tunnel", "run", "teamflow"]
            proc = subprocess.Popen(cmd, cwd=ROOT)
            log("OK", f"Cloudflare Tunnel 기동 완료 (PID: {proc.pid})")
            return proc

        def start_maintenance() -> subprocess.Popen:
            log("OK", "보존기간 삭제·성문 폐기·만료 세션·알림 점검을 시작합니다")
            return subprocess.Popen(
                [str(VENV_PYTHON), "-X", "utf8", "-m", "teamflow.jobs.local_maintenance"],
                cwd=ROOT,
                env=env,
            )

        def start_worker() -> subprocess.Popen:
            log("OK", "서버와 분리된 회의 처리 워커를 시작합니다")
            return subprocess.Popen(
                [str(VENV_PYTHON), "-X", "utf8", "-m", "teamflow.jobs.local_worker"],
                cwd=ROOT,
                env=env,
            )

        def start_github() -> subprocess.Popen:
            log("OK", "GitHub 수집 워커를 시작합니다")
            return subprocess.Popen(
                [str(VENV_PYTHON), "-X", "utf8", "-m", "teamflow.jobs.local_github"],
                cwd=ROOT,
                env=env,
            )

        github_enabled = args.with_github or bool(
            env.get("GITHUB_APP_ID") or env.get("GITHUB_WEBHOOK_SECRET")
        )

        # 1. 초기 기동
        if not args.no_ai_hub:
            hub_sup = SupervisedProcess(
                name="공유 GPU AI 허브(:8830)",
                starter=start_ai_hub,
                health_url="http://127.0.0.1:8830/health",
            )
            hub_sup.start()
            supervisors.append(hub_sup)
            time.sleep(1.5)

        backend_sup = SupervisedProcess(
            name="TeamFlow 백엔드(:8811)",
            starter=start_backend,
            health_url="http://127.0.0.1:8811/health",
        )
        backend_sup.start()
        supervisors.append(backend_sup)

        if args.with_showcase:
            sc_sup = SupervisedProcess(
                name="AI Showcase Studio(:8820)",
                starter=start_showcase,
                health_url="http://127.0.0.1:8820/api/showcase/health",
            )
            sc_sup.start()
            supervisors.append(sc_sup)

        time.sleep(2.0)
        if not args.no_tunnel:
            tun_sup = SupervisedProcess(name="Cloudflare 터널", starter=start_tunnel)
            tun_sup.start()
            supervisors.append(tun_sup)

        maint_sup = SupervisedProcess(name="유지보수 실행기", starter=start_maintenance)
        maint_sup.start()
        supervisors.append(maint_sup)

        worker_sup = SupervisedProcess(name="회의 처리 워커", starter=start_worker)
        worker_sup.start()
        supervisors.append(worker_sup)

        if github_enabled:
            gh_sup = SupervisedProcess(name="GitHub 수집 워커", starter=start_github)
            gh_sup.start()
            supervisors.append(gh_sup)

        last_health_check = time.monotonic()

        # 2. 감시 루프
        while True:
            time.sleep(3.0)
            now = time.monotonic()
            for sup in supervisors:
                sup.tick_alive(now)

            if now - last_health_check >= 12.0:
                last_health_check = now
                for sup in supervisors:
                    sup.tick_health()
    except KeyboardInterrupt:
        pass
    finally:
        shutdown(exit_process=False)


if __name__ == "__main__":
    main()
