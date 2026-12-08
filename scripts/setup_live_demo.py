#!/usr/bin/env python3
"""실사용 서버(:8811)에 시연 계정 3명과 실제 AI 파이프라인 산출물을 하드코딩 없이 세팅한다.

`scripts/seed_demo.py`(오프라인/CI용 DB 직접 주입)와 달리, 이 스크립트는
실제 팀원 3명(`minsu@example.com`, `haneul@example.com`, `jiwon@example.com`)이
실제 HTTP API(`/api/auth/signup`, `/api/projects`, `/api/projects/join`,
`/api/meetings/*/consent`, `/api/meetings/*/tracks/*/chunks/*`,
`/api/meetings/*/candidates/review`, `/api/channels/*/messages`,
`/api/meetings/*/minutes`)와 실제 RTX 4090 AI 파이프라인(`local_worker` + `:8830`)을
그대로 통과해 데이터를 쌓는다.

사용법:
    .venv\\Scripts\\python.exe -X utf8 scripts/setup_live_demo.py
    .venv\\Scripts\\python.exe -X utf8 scripts/setup_live_demo.py --base-url http://127.0.0.1:8811
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "backend"), str(ROOT / "packages")):
    if p not in sys.path:
        sys.path.insert(0, p)

from showcase.backend.meeting_synth import find_ffmpeg_binary  # noqa: E402

DEMO_PASSWORD = "teamflow-demo"
PROJECT_TITLE = "TeamFlow AI 시연 프로젝트"

DEMO_USERS: list[dict[str, Any]] = [
    {
        "name": "김민수",
        "email": "minsu@example.com",
        "bio": "팀장 · 백엔드 API 및 로컬 RTX 4090 AI 파이프라인 담당",
        "role_shares": {"developer": 1.0},
        "pitch": 0.80,  # 중저음 남성 톤
        "eq": "highpass=f=65,equalizer=f=180:t=q:w=1.2:g=3",
    },
    {
        "name": "이하늘",
        "email": "haneul@example.com",
        "bio": "프런트엔드 UI · 서비스 기획 및 사용자 경험 담당",
        "role_shares": {"developer": 0.7, "planner": 0.3},
        "pitch": 1.00,  # 기본 여성 톤
        "eq": "highpass=f=80",
    },
    {
        "name": "박지원",
        "email": "jiwon@example.com",
        "bio": "UI 디자인 · 전시 판넬 및 데이터 모델링 담당",
        "role_shares": {"developer": 0.6, "designer": 0.4},
        "pitch": 1.14,  # 밝은 고음 톤
        "eq": "highpass=f=110,equalizer=f=2800:t=q:w=1.2:g=2",
    },
]

MEETING_1_SCRIPT: list[tuple[int, str]] = [
    (
        0,
        "안녕하세요. 팀플로우 캡스톤 1주차 정기회의를 시작하겠습니다. "
        "서버와 AI 구조는 FastAPI와 내 PC 그래픽카드 로컬 추론으로 최종 확정하기로 결정했습니다.",
    ),
    (
        1,
        "좋아요, 동의합니다. 제가 이번 주 목요일까지 메인 대시보드와 "
        "칸반 보드 화면 구현을 맡아서 작성하겠습니다.",
    ),
    (
        2,
        "그럼 저는 이번 주 금요일까지 전시 판넬 디자인 시안과 "
        "서비스 흐름도 그래픽을 정리해서 공유하겠습니다.",
    ),
    (
        0,
        "고맙습니다. 저는 내일까지 실시간 음성 자막 스트리밍 API와 "
        "세션 격리 보안 점검을 완료하겠습니다.",
    ),
]

MEETING_2_SCRIPT: list[tuple[int, str]] = [
    (
        0,
        "이번 전시회 부스 발표 순서는 체험 시연을 먼저 보여주고 "
        "마지막에 질의응답을 받기로 결정했습니다.",
    ),
    (
        1,
        "네, 동의합니다. 제가 이번 주 금요일까지 발표 슬라이드 최종본과 "
        "부스 안내 리플릿 초안을 맡아서 정리하겠습니다.",
    ),
    (
        2,
        "그럼 저는 다음 주 월요일까지 시연용 QR코드 스탠드 인쇄 발주와 "
        "현장 노트북 점검을 완료하겠습니다.",
    ),
    (
        1,
        "아 그런데 어제 학교 앞에서 먹은 점심 파스타 가게가 정말 맛있더라고요.",
    ),
    (
        2,
        "혹시 리허설 발표장 마이크 세팅은 몇 시부터 들어가서 테스트할 수 있나요?",
    ),
]


def _read_ebml_vint(data: bytes, offset: int) -> tuple[int, int] | None:
    """EBML 가변 길이 정수(VINT)의 (값, 바이트 길이)를 읽는다."""
    if offset >= len(data):
        return None
    first = data[offset]
    if first == 0:
        return None
    length = 1
    mask = 0x80
    while not (first & mask):
        mask >>= 1
        length += 1
        if length > 8 or offset + length > len(data):
            return None
    value = first & (mask - 1)
    for b in data[offset + 1 : offset + length]:
        value = (value << 8) | b
    return value, length


def _split_webm_clusters(data: bytes) -> list[bytes]:
    """연속 WebM 스트림을 실제 Chrome MediaRecorder.start(5000) 과 동일하게 Cluster 경계로 나눈다.

    - chunk[0]: EBML 헤더 + Segment/Tracks + 첫 Cluster (0~5초)
    - chunk[1..N-1]: 각 Cluster (`1F 43 B6 75` 시작, 5초 단위)
    - `b"".join(chunks) == data` 가 정확히 성립해 서버 청크 디코더(`FfmpegChunkDecoder`)와
      브라우저 `<audio>` HTTP Range 재생(`track_audio`) 양쪽 모두 100% 정상 동작한다.
    """
    cluster_id = b"\x1f\x43\xb6\x75"
    first = data.find(cluster_id)
    if first == -1:
        return [data]

    offsets: list[int] = [first]
    pos = first
    while pos < len(data):
        if data[pos : pos + 4] != cluster_id:
            nxt = data.find(cluster_id, pos)
            if nxt == -1:
                break
            offsets.append(nxt)
            pos = nxt
            continue
        vint = _read_ebml_vint(data, pos + 4)
        if vint is None:
            break
        size, vint_len = vint
        all_ones = (1 << (7 * vint_len)) - 1
        if size == all_ones or size <= 0:
            nxt = data.find(cluster_id, pos + 4 + vint_len)
            if nxt == -1:
                break
            offsets.append(nxt)
            pos = nxt
            continue
        next_pos = pos + 4 + vint_len + size
        if next_pos >= len(data):
            break
        if data[next_pos : next_pos + 4] == cluster_id:
            offsets.append(next_pos)
            pos = next_pos
        else:
            # 끝부분 Cues 등은 마지막 청크에 그대로 붙여 원본 바이트를 100% 보존한다.
            break

    chunks: list[bytes] = []
    for i in range(len(offsets)):
        start = 0 if i == 0 else offsets[i]
        end = offsets[i + 1] if i + 1 < len(offsets) else len(data)
        chunks.append(data[start:end])
    return chunks


def _synth_aligned_webm_tracks(
    script: list[tuple[int, str]],
    num_speakers: int,
    *,
    timeslice_ms: int = 5_000,
) -> tuple[dict[int, list[bytes]], int]:
    """대화 대본을 화자별 동기화된 5초 단위 WebM/Opus 청크 스트림 3개로 오프라인 합성한다.

    각 화자가 말할 때 다른 화자 트랙에는 정확히 같은 길이의 무음을 채워
    실제 다중 트랙 회의 녹음(MediaRecorder.start(5000))과 완전히 동일한 타임라인을 만든다.
    """
    ffmpeg_bin = find_ffmpeg_binary()
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg 를 찾을 수 없습니다.")

    with tempfile.TemporaryDirectory(prefix="tf_live_demo_") as tmp_str:
        tmp = Path(tmp_str)
        manifest = [
            {"idx": idx, "speaker_idx": spk_idx, "text": txt}
            for idx, (spk_idx, txt) in enumerate(script)
        ]
        manifest_path = tmp / "lines.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

        ps_script = r"""
param([string]$ManifestPath, [string]$OutDir)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$voices = $synth.GetInstalledVoices() | Where-Object { $_.Enabled }
$koVoice = $voices | Where-Object { $_.VoiceInfo.Culture.Name -like 'ko*' } | Select-Object -First 1
if ($koVoice) { $synth.SelectVoice($koVoice.VoiceInfo.Name) }
$synth.Rate = 0
$items = Get-Content -Raw -Encoding UTF8 $ManifestPath | ConvertFrom-Json
foreach ($it in $items) {
    $wavPath = Join-Path $OutDir ("raw_" + $it.idx + ".wav")
    $synth.SetOutputToWaveFile($wavPath)
    $synth.Speak([string]$it.text)
    $synth.SetOutputToNull()
}
$synth.Dispose()
"""
        ps_path = tmp / "tts.ps1"
        ps_path.write_text(ps_script, encoding="utf-8-sig")
        res = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ps_path),
                str(manifest_path),
                str(tmp),
            ],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"SAPI TTS 실패: {res.stderr.strip()}")

        sr = 16_000
        lead_silence = b"\x00\x00" * int(sr * 0.5)
        gap_silence = b"\x00\x00" * int(sr * 0.6)
        speaker_pcms: dict[int, bytearray] = {
            i: bytearray(lead_silence) for i in range(num_speakers)
        }

        for idx, (spk_idx, _txt) in enumerate(script):
            raw_wav = tmp / f"raw_{idx}.wav"
            shaped_wav = tmp / f"shaped_{idx}.wav"
            user_cfg = DEMO_USERS[spk_idx]
            pitch = float(user_cfg["pitch"])
            atempo = 1.0 / pitch
            eq = str(user_cfg["eq"])
            af = (
                f"asetrate=16000*{pitch:.4f},aresample=16000,"
                f"atempo={atempo:.4f},{eq},dynaudnorm=f=150:g=11"
            )
            ff = subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(raw_wav),
                    "-ar",
                    str(sr),
                    "-ac",
                    "1",
                    "-af",
                    af,
                    "-c:a",
                    "pcm_s16le",
                    str(shaped_wav),
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if ff.returncode != 0 or not shaped_wav.is_file():
                raise RuntimeError(f"ffmpeg 음색 변환 실패: {ff.stderr.strip()}")
            with wave.open(str(shaped_wav), "rb") as wf:
                frames = wf.readframes(wf.getnframes())
            sil_same_len = b"\x00" * len(frames)
            for s_idx in range(num_speakers):
                speaker_pcms[s_idx].extend(frames if s_idx == spk_idx else sil_same_len)
                speaker_pcms[s_idx].extend(gap_silence)

        total_samples = len(speaker_pcms[0]) // 2
        duration_ms = max(2000, round(total_samples / sr * 1000))

        webm_tracks: dict[int, list[bytes]] = {}
        for s_idx in range(num_speakers):
            full_wav = tmp / f"track_{s_idx}.wav"
            full_webm = tmp / f"track_{s_idx}.webm"
            with wave.open(str(full_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(bytes(speaker_pcms[s_idx]))
            enc = subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(full_wav),
                    "-c:a",
                    "libopus",
                    "-b:a",
                    "32k",
                    "-cluster_time_limit",
                    str(timeslice_ms),
                    "-f",
                    "webm",
                    str(full_webm),
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if enc.returncode != 0 or not full_webm.is_file():
                raise RuntimeError(f"ffmpeg webm 인코딩 실패: {enc.stderr.strip()}")
            webm_tracks[s_idx] = _split_webm_clusters(full_webm.read_bytes())

        return webm_tracks, duration_ms


def _auth_client(base_url: str, u: dict[str, Any]) -> tuple[httpx.Client, int]:
    """실제 /api/auth/login 또는 /api/auth/signup 으로 인증된 클라이언트를 반환한다."""
    client = httpx.Client(
        base_url=base_url,
        timeout=60.0,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
            )
        },
    )
    r = client.post(
        "/api/auth/login",
        json={"email": u["email"], "password": DEMO_PASSWORD},
    )
    if r.status_code == 200:
        uid = int(r.json()["user_id"])
    else:
        r = client.post(
            "/api/auth/signup",
            json={"name": u["name"], "email": u["email"], "password": DEMO_PASSWORD},
        )
        if r.status_code not in {200, 201}:
            raise RuntimeError(f"가입 실패 ({u['email']}): {r.status_code} {r.text}")
        uid = int(r.json()["user_id"])

    # 프로필(이름·자기소개) 실 API 로 업데이트
    pr = client.patch(
        "/api/auth/me/profile",
        json={"name": u["name"], "bio": u["bio"]},
    )
    if pr.status_code != 200:
        raise RuntimeError(f"프로필 갱신 실패 ({u['email']}): {pr.status_code} {pr.text}")
    return client, uid


def _record_and_process_meeting(
    *,
    clients: list[httpx.Client],
    project_id: int,
    title: str,
    script: list[tuple[int, str]],
) -> int:
    """실제 멀티트랙 동의 → WebM/Opus 업로드 → RTX 4090 로컬 워커 분석까지 완주한다."""
    print(f"  [회의 생성] '{title}' — 3인 동기화 음성(WebM/Opus) 합성 중...")
    webm_tracks, duration_ms = _synth_aligned_webm_tracks(script, len(clients))

    m_resp = clients[0].post(
        f"/api/projects/{project_id}/meetings",
        json={"title": title},
    )
    m_resp.raise_for_status()
    meeting_id = int(m_resp.json()["meeting_id"])

    # 1) 3명 전원 실제 녹음·원본 보관 동의 제출
    for c in clients:
        for ctype in ("recording", "raw_audio_retention"):
            cr = c.post(
                f"/api/meetings/{meeting_id}/consent",
                json={"consent_type": ctype, "consented": True},
            )
            cr.raise_for_status()

    # 2) 3명 각각 본인 트랙 생성 → 5초 단위 WebM 청크 업로드 → 정상 종료 (전원 완료 시 자동 큐잉!)
    timeslice_ms = 5_000
    started_at = datetime.now(UTC) - timedelta(milliseconds=duration_ms + 1000)
    ended_at = started_at + timedelta(milliseconds=duration_ms)
    started_at_ms = int(started_at.timestamp() * 1000)

    for idx, c in enumerate(clients):
        tr = c.post(
            f"/api/meetings/{meeting_id}/tracks",
            json={
                "started_at": started_at.isoformat(),
                "device_label": f"{DEMO_USERS[idx]['name']} 마이크",
                "sample_rate": 48000,
            },
        )
        tr.raise_for_status()
        track_id = int(tr.json()["track_id"])

        chunks = webm_tracks[idx]
        n_chunks = len(chunks)
        for seq, chunk_bytes in enumerate(chunks):
            if seq == n_chunks - 1:
                t_ms = duration_ms
            else:
                t_ms = min(duration_ms - (n_chunks - 1 - seq) * 100, (seq + 1) * timeslice_ms)
            put_r = c.put(
                f"/api/meetings/{meeting_id}/tracks/{track_id}/chunks/{seq}",
                content=chunk_bytes,
                headers={
                    "Content-Type": "audio/webm",
                    "X-Client-At-Ms": str(started_at_ms + t_ms),
                },
            )
            put_r.raise_for_status()

        comp_r = c.post(
            f"/api/meetings/{meeting_id}/tracks/{track_id}/complete",
            json={
                "started_at": started_at.isoformat(),
                "ended_at": ended_at.isoformat(),
                "coverage": 1.0,
                "total_gap_ms": 0,
                "longest_gap_ms": 0,
                "gaps": [],
                "capture_confidence": 0.98,
                "capture_warnings": [],
                "timeslice_ms": timeslice_ms,
            },
        )
        comp_r.raise_for_status()
        cdata = comp_r.json()
        print(
            f"    · {DEMO_USERS[idx]['name']} 트랙 #{track_id} 업로드 완료 "
            f"(chunks={n_chunks}, usable={cdata['usable']}, coverage={cdata['coverage']}, "
            f"queued={cdata['meeting_queued']})"
        )

    # 3) 실제 local_worker + RTX 4090 AI 파이프라인 처리 완료 대기
    print(f"  [AI 파이프라인] 회의 #{meeting_id} RTX 4090 처리 대기 중...")
    deadline = time.monotonic() + 300.0
    last_label = ""
    while time.monotonic() < deadline:
        detail = clients[0].get(f"/api/meetings/{meeting_id}").json()
        prog = clients[0].get(f"/api/meetings/{meeting_id}/progress").json()
        st = str(detail.get("status") or "")
        stage = str(prog.get("stage") or "")
        msg = str(prog.get("message") or prog.get("detail") or "")
        label = f"{st}|{stage}|{msg}"
        if label != last_label:
            print(f"    → status={st} stage={stage or '-'} ({msg})")
            last_label = label
        if st in {"needs_review", "confirmed"}:
            return meeting_id
        if st == "failed":
            raise RuntimeError(f"회의 #{meeting_id} AI 처리 실패: detail={detail} prog={prog}")
        time.sleep(2.0)
    raise TimeoutError(f"회의 #{meeting_id} AI 처리 시간 초과")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="실사용 TeamFlow 서버에 시연 계정·실제 AI 데이터 세팅"
    )
    parser.add_argument("--base-url", default="https://teamflow-ai.stream")
    args = parser.parse_args()

    print(f"=== TeamFlow AI 실사용 시연 계정 세팅 ({args.base_url}) ===")
    clients: list[httpx.Client] = []
    user_ids: list[int] = []
    try:
        for u in DEMO_USERS:
            c, uid = _auth_client(args.base_url, u)
            clients.append(c)
            user_ids.append(uid)
            print(f"  [계정 준비] {u['name']} ({u['email']}) -> user_id={uid}")

        # 기존 동일 제목 프로젝트가 있으면 재사용 여부 확인
        existing_projs = clients[0].get("/api/projects").json()
        matched = next((p for p in existing_projs if p.get("title") == PROJECT_TITLE), None)
        if matched is not None:
            print(
                f"이미 '{PROJECT_TITLE}' (project_id={matched['project_id']}) 가 존재합니다. "
                "중복 생성을 건너뜁니다."
            )
            return

        # 1) 김민수가 프로젝트 생성 -> 초대 코드로 이하늘·박지원 실제 가입
        pr = clients[0].post("/api/projects", json={"title": PROJECT_TITLE})
        pr.raise_for_status()
        pdata = pr.json()
        project_id = int(pdata["project_id"])
        invite_code = str(pdata["invite_code"])
        print(f"  [프로젝트 생성] '{PROJECT_TITLE}' (id={project_id}, invite={invite_code})")

        for idx in (1, 2):
            jr = clients[idx].post("/api/projects/join", json={"invite_code": invite_code})
            jr.raise_for_status()
            print(f"    · {DEMO_USERS[idx]['name']} 초대 코드로 프로젝트 참여 완료")

        # 2) 각 팀원 본인 역할 비중 설정
        for idx, c in enumerate(clients):
            rr = c.patch(
                f"/api/projects/{project_id}/members/me",
                json={"role_shares": DEMO_USERS[idx]["role_shares"]},
            )
            rr.raise_for_status()

        # 3) 회의 1: 실제 녹음 -> RTX 4090 AI 처리 -> 실제 승인 -> 칸반 진행/완료 -> 회의록 생성
        m1_id = _record_and_process_meeting(
            clients=clients,
            project_id=project_id,
            title="1주차 기획 · 역할 분담 회의",
            script=MEETING_1_SCRIPT,
        )
        m1_cands = clients[0].get(f"/api/meetings/{m1_id}/candidates").json()
        print(f"  [회의 1 AI 추출] 업무 후보 {len(m1_cands)}건 확인")

        next_fri = (datetime.now(UTC) + timedelta(days=5)).strftime("%Y-%m-%d")
        review_items = []
        for idx, cand in enumerate(m1_cands):
            if cand.get("review_status") != "pending":
                continue
            item: dict[str, Any] = {
                "candidate_id": cand["id"],
                "approve": True,
                "note": "1주차 회의 합의 사항 확인 후 승인",
            }
            if cand.get("assignee_id") is None:
                item["assignee_override"] = user_ids[idx % len(user_ids)]
            if not cand.get("deadline"):
                item["deadline_override"] = next_fri
            review_items.append(item)

        approved_task_ids: list[int] = []
        if review_items:
            rv = clients[0].post(
                f"/api/meetings/{m1_id}/candidates/review",
                json={"items": review_items},
            )
            rv.raise_for_status()
            rv_data = rv.json()
            approved_task_ids = list(rv_data.get("approved_task_ids") or [])
            print(
                f"  [회의 1 팀 승인] {rv_data.get('approved_count')}건 칸반 등록 완료 "
                f"(task_ids={approved_task_ids}, failures={rv_data.get('failures')})"
            )

        # 승인된 실제 칸반 업무 상태를 진행 중/완료로 옮겨 실제 협업 상태 연출
        if len(approved_task_ids) >= 1:
            clients[0].patch(
                f"/api/projects/{project_id}/tasks/{approved_task_ids[0]}",
                json={"status": "done"},
            ).raise_for_status()
        if len(approved_task_ids) >= 2:
            clients[1].patch(
                f"/api/projects/{project_id}/tasks/{approved_task_ids[1]}",
                json={"status": "in_progress"},
            ).raise_for_status()

        # 회의 1 공식 회의록 생성
        min_r = clients[0].post(f"/api/meetings/{m1_id}/minutes")
        if min_r.status_code == 201:
            rid = min_r.json()["id"]
            print(f"  [회의록 생성] 회의 #{m1_id} 회의록 생성 완료 (report_id={rid})")

        # 4) 회의 2: 실제 녹음 -> RTX 4090 AI 처리 -> 검토 대기(needs_review) 상태로 유지!
        m2_id = _record_and_process_meeting(
            clients=clients,
            project_id=project_id,
            title="2주차 전시 시연 최종 점검 회의",
            script=MEETING_2_SCRIPT,
        )
        m2_cands = clients[0].get(f"/api/meetings/{m2_id}/candidates").json()
        print(f"  [회의 2 검토 대기] AI 업무 후보 {len(m2_cands)}건 승인 대기 상태로 준비 완료")

        # 5) 실제 팀 채팅 채널(#일반, #전시-준비) 메시지 작성
        channels = clients[0].get(f"/api/projects/{project_id}/channels").json()
        general_ch = channels[0]["id"] if channels else None
        booth_ch_r = clients[0].post(
            f"/api/projects/{project_id}/channels",
            json={"kind": "text", "name": "전시-준비"},
        )
        booth_ch_r.raise_for_status()
        booth_ch = int(booth_ch_r.json()["id"])

        if general_ch is not None:
            for c_idx, body in (
                (
                    0,
                    "1주차 회의록과 승인된 업무 카드가 칸반 보드에 반영됐습니다! "
                    "진행 상태 바로 업데이트해 주세요.",
                ),
                (
                    1,
                    "확인했습니다! 대시보드랑 칸반 화면 마무리 중이고, "
                    "2주차 회의 후보들도 같이 검토해 볼게요.",
                ),
                (
                    2,
                    "전시 판넬 디자인 시안과 QR 스탠드 시안 준비했습니다. "
                    "@김민수 내일 리허설 전에 최종 확인 부탁드려요!",
                ),
            ):
                clients[c_idx].post(
                    f"/api/channels/{general_ch}/messages",
                    json={"body": body},
                ).raise_for_status()

        for c_idx, body in (
            (
                0,
                "@이하늘 이번 주 금요일까지 발표 슬라이드 최종본과 "
                "부스 안내 리플릿 점검 부탁드려요",
            ),
            (
                2,
                "전시 부스 테이블 QR 안내판 출력본 확인했습니다. "
                "스마트폰으로 스캔하면 1클릭 체험관 바로 열립니다!",
            ),
        ):
            clients[c_idx].post(
                f"/api/channels/{booth_ch}/messages",
                json={"body": body},
            ).raise_for_status()

        # 6) 실제 기여도 엔진 계산 확인
        contrib = clients[0].get(f"/api/projects/{project_id}/contributions").json()
        print(
            f"  [실제 기여도 산정 완료] 팀원 {len(contrib.get('members', []))}명, "
            f"회의 #{m1_id}(승인 완료) + 회의 #{m2_id}(검토 대기)"
        )
        print("\n=== 세팅 완료! 바로 로그인해서 테스트할 수 있습니다 ===")
        print(f"  프로젝트: {PROJECT_TITLE} (id={project_id}, 초대코드={invite_code})")
        for u in DEMO_USERS:
            print(f"  • {u['name']}: {u['email']} / {DEMO_PASSWORD}")
    finally:
        for c in clients:
            c.close()


if __name__ == "__main__":
    main()
