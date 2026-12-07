#!/usr/bin/env python3
"""TeamFlow AI - 자동 복구 및 항시 가동 워치독(Watchdog).

기능:
1. 백엔드 서버(FastAPI/Uvicorn) 및 Cloudflare Tunnel 상시 감시
2. 프로세스가 강제 종료되거나 충돌하면 즉시 자동 감지 및 재시작
3. 서버가 살아있으나 응답이 멈춘 상태(Deadlock/Hang) 감지 시 자동 복구
4. Ctrl+C 종료 시 자식 프로세스들까지 깔끔하게 정리
"""

from __future__ import annotations

import datetime
import argparse
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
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


def log(level: str, msg: str) -> None:
    now = datetime.datetime.now().strftime("%H:%M:%S")
    color = C_GREEN if level == "OK" else (C_YELLOW if level == "WARN" else (C_RED if level == "ERR" else C_CYAN))
    print(f"{C_GRAY}[{now}]{C_RESET} {color}[{level}]{C_RESET} {msg}", flush=True)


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
                            text=True, stderr=subprocess.DEVNULL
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
            log("WARN", f"포트 {port}를 점유 중인 기존 프로세스(PID: {pid}, {name})를 안전하게 정리합니다...")
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False)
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
        req = urllib.request.Request(url, headers={"User-Agent": "TeamFlowWatchdog/1.0"})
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
            capture_output=True, check=False,
        )
    else:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-tunnel", action="store_true", help="로컬 서버와 워커만 실행")
    parser.add_argument("--managed-windows", action="store_true", help="Windows 운영 예약 작업 모드")
    parser.add_argument("--force", action="store_true", help="기존 TeamFlow 프로세스가 포트를 점유 중인 경우 강제 종료 후 시작")
    parser.add_argument("--with-github", action="store_true", help="GitHub 연동 워커 강제 활성화")
    parser.add_argument("--with-showcase", action="store_true", help="독립 AI Showcase Studio(:8820) 동시 기동")
    parser.add_argument("--no-ai-hub", action="store_true", help="공유 로컬 GPU AI 허브(:8830) 비활성화")
    args = parser.parse_args()

    data_dir = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    prod_db = data_dir / "teamflow.db"
    legacy_db = ROOT / "demo.db"
    if not prod_db.exists() and legacy_db.exists():
        import shutil

        shutil.copy2(legacy_db, prod_db)
        log("OK", f"기존 DB를 운영 경로로 이관했습니다: {prod_db}")

    if args.managed_windows:
        if not prod_db.is_file():
            parser.exit(78, "운영 DB(data/teamflow.db)를 찾지 못했습니다. 저장 위치를 확인해 주세요.\n")
        from run_windows_watchdog import contain_process_tree

        # 이번 워치독이 죽으면 실행기가 살아 있어도 이전 워커가 남지 않습니다.
        contain_process_tree()
    print(f"\n{C_BOLD}{C_CYAN}==================================================================={C_RESET}")
    print(f"{C_BOLD}{C_CYAN}    TeamFlow AI - RTX 4090 로컬 무중단 서버 워치독(Watchdog)       {C_RESET}")
    print(f"{C_BOLD}{C_CYAN}==================================================================={C_RESET}")
    print(f" * 실사용 웹앱 (외부)    : {C_BOLD}https://teamflow-ai.stream/app{C_RESET}")
    print(f" * 실사용 웹앱 (로컬)    : http://127.0.0.1:8811/app")
    if not args.no_ai_hub:
        print(f" * 공유 GPU AI 허브      : http://127.0.0.1:8830/health")
    if args.with_showcase:
        print(f" * 독립 AI Showcase      : {C_BOLD}http://127.0.0.1:8820{C_RESET}")
    print(f" * 상태 정책             : 비정상 종료 / 응답 지연 발생 시 즉각 자동 복구")
    print(f"{C_GRAY}종료하려면 Ctrl+C 를 누르세요.{C_RESET}\n")

    free_port(8811, force=args.force)
    if not args.no_ai_hub:
        free_port(8830, force=args.force)
    if args.with_showcase:
        free_port(8820, force=args.force)

    # DB 확인
    if not prod_db.exists():
        log("WARN", "data/teamflow.db 가 없어 깨끗한 초기 워크스페이스를 생성합니다...")
        init_env = os.environ.copy()
        init_env["DATABASE_URL"] = f"sqlite:///{prod_db.as_posix()}"
        subprocess.run(
            [str(VENV_PYTHON), "-X", "utf8", "scripts/init_clean_db.py"],
            cwd=ROOT,
            env=init_env,
            check=True,
        )

    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{prod_db.as_posix()}"
    env["TEAMFLOW_DB_URL"] = env["DATABASE_URL"]
    env["PYTHONPATH"] = os.pathsep.join([".", "packages", "backend"])
    env["PYTHONUTF8"] = "1"
    env["DEBUG"] = "false"
    env["LOCAL_PROCESSING"] = "true"
    env["TRUST_CF_PROXY"] = "1"
    env.setdefault("AI_HUB_URL", "http://127.0.0.1:8830")

    ai_hub_proc: subprocess.Popen | None = None
    backend_proc: subprocess.Popen | None = None
    showcase_proc: subprocess.Popen | None = None
    tunnel_proc: subprocess.Popen | None = None
    maintenance_proc: subprocess.Popen | None = None
    worker_proc: subprocess.Popen | None = None
    github_proc: subprocess.Popen | None = None
    health_failures = 0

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
        proc = subprocess.Popen(cmd, cwd=ROOT, env=env)
        log("OK", f"AI Showcase Studio 기동 완료 (PID: {proc.pid})")
        return proc

    def start_tunnel() -> subprocess.Popen:
        log("OK", "Cloudflare Tunnel(https://teamflow-ai.stream) 시작 중...")
        cmd = ["cloudflared", "tunnel", "run", "teamflow"]
        proc = subprocess.Popen(cmd, cwd=ROOT)
        log("OK", f"Cloudflare Tunnel 기동 완료 (PID: {proc.pid})")
        return proc

    def start_maintenance() -> subprocess.Popen:
        log("OK", "보존기간 삭제·성문 폐기·알림 점검을 시작합니다")
        return subprocess.Popen(
            [str(VENV_PYTHON), "-m", "teamflow.jobs.local_maintenance"], cwd=ROOT, env=env,
        )

    def start_worker() -> subprocess.Popen:
        log("OK", "서버와 분리된 회의 처리 워커를 시작합니다")
        return subprocess.Popen(
            [str(VENV_PYTHON), "-m", "teamflow.jobs.local_worker"], cwd=ROOT, env=env,
        )

    def shutdown(signum=None, frame=None):
        print(f"\n{C_YELLOW}[!] 워치독 종료 신호를 수신했습니다. 프로세스들을 안전하게 정리합니다...{C_RESET}")
        for p, _name in [
            (showcase_proc, "AI Showcase"),
            (backend_proc, "백엔드"),
            (ai_hub_proc, "AI 허브"),
            (tunnel_proc, "터널"),
            (maintenance_proc, "유지보수"),
            (worker_proc, "회의 워커"),
            (github_proc, "GitHub 워커"),
        ]:
            if p and p.poll() is None:
                stop_process(p)
        log("OK", "모든 서비스가 안전하게 종료되었습니다.")
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    github_enabled = args.with_github or bool(
        env.get("GITHUB_APP_ID") or env.get("GITHUB_WEBHOOK_SECRET")
    )

    # 1. 초기 가동
    if not args.no_ai_hub:
        ai_hub_proc = start_ai_hub()
        time.sleep(1.5)
    backend_proc = start_backend()
    if args.with_showcase:
        showcase_proc = start_showcase()
    time.sleep(2)
    tunnel_proc = None if args.no_tunnel else start_tunnel()
    maintenance_proc = start_maintenance()
    worker_proc = start_worker()
    if github_enabled:
        github_proc = subprocess.Popen(
            [str(VENV_PYTHON), "-m", "teamflow.jobs.local_github"], cwd=ROOT, env=env,
        )

    last_health_check = time.time()

    # 2. 감시 루프
    try:
        while True:
            time.sleep(3)

            if not args.no_ai_hub and (ai_hub_proc is None or ai_hub_proc.poll() is not None):
                log("ERR", "공유 GPU AI 허브(:8830) 비정상 종료 감지! 2초 후 재기동합니다...")
                time.sleep(2)
                ai_hub_proc = start_ai_hub()

            # A. 백엔드 종료 감지
            if backend_proc is None or backend_proc.poll() is not None:
                code = backend_proc.poll() if backend_proc else "None"
                log("ERR", f"백엔드 프로세스 비정상 종료 감지! (종료코드: {code})")
                log("WARN", "2초 후 백엔드 서버를 자동으로 다시 기동합니다...")
                time.sleep(2)
                backend_proc = start_backend()
                health_failures = 0

            if args.with_showcase and (showcase_proc is None or showcase_proc.poll() is not None):
                log("WARN", "AI Showcase Studio(:8820) 재기동 중...")
                showcase_proc = start_showcase()

            # B. 터널 종료 감지
            if not args.no_tunnel and (tunnel_proc is None or tunnel_proc.poll() is not None):
                code = tunnel_proc.poll() if tunnel_proc else "None"
                log("ERR", f"Cloudflare 터널 비정상 종료 감지! (종료코드: {code})")
                log("WARN", "2초 후 터널을 자동으로 다시 기동합니다...")
                time.sleep(2)
                tunnel_proc = start_tunnel()

            if maintenance_proc is None or maintenance_proc.poll() is not None:
                log("WARN", "유지보수 실행기를 다시 시작합니다")
                maintenance_proc = start_maintenance()

            if worker_proc is None or worker_proc.poll() is not None:
                log("WARN", "회의 처리 워커를 다시 시작합니다")
                worker_proc = start_worker()

            if github_enabled and (github_proc is None or github_proc.poll() is not None):
                log("WARN", "GitHub 수집 워커를 다시 시작합니다")
                github_proc = subprocess.Popen(
                    [str(VENV_PYTHON), "-m", "teamflow.jobs.local_github"], cwd=ROOT, env=env,
                )

            # C. 응답 상태(Health Check) 감시 (12초 주기)
            if time.time() - last_health_check >= 12:
                last_health_check = time.time()
                is_healthy = check_health()
                if is_healthy:
                    health_failures = 0
                else:
                    health_failures += 1
                    log("WARN", f"서버 무응답 감지 ({health_failures}/3 회)")
                    if health_failures >= 3:
                        log("ERR", "서버가 3회 연속 무응답(Freeze/Deadlock) 상태입니다! 프로세스를 강제 재시작합니다.")
                        try:
                            stop_process(backend_proc)
                        except Exception:
                            pass
                        backend_proc = start_backend()
                        health_failures = 0

    except KeyboardInterrupt:
        shutdown()


if __name__ == "__main__":
    main()
