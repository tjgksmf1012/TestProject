"""임의 회의 대본 → 다중 화자 한국어/영어 회의 녹음(WAV) 오프라인 합성기.

Windows 내장 오프라인 음성합성(System.Speech: Microsoft Heami / Zira)과 ffmpeg 피치·음색
분리(asetrate + atempo)를 조합해, 외부 유료 API 나 인터넷 없이도 화자별로 목소리가 뚜렷하게
구분되는 16kHz Mono PCM WAV 회의 녹음 파일을 2~4초 안에 생성합니다.
(Linux/CI 또는 TEAMFLOW_AI_FAKE=1 환경에서는 결정적 멀티톤 WAV 로 안전 폴백)
"""

from __future__ import annotations

import io
import math
import os
import re
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any

TARGET_SR = 16_000
MAX_SYNTH_UTTERANCES = 16
MAX_SYNTH_TOTAL_CHARS = 2400

# 화자별 음색·피치 프로파일 (pyannote 3.1 화자 분리가 안정적으로 구분하는 음역대)
# (pitch_ratio, eq_filter) — atempo = 1 / pitch_ratio 로 원래 말하기 속도를 유지
_SPEAKER_PROFILES: tuple[tuple[float, str], ...] = (
    (1.00, "highpass=f=80"),  # 화자 1: 자연스러운 기본 여성 톤
    (0.79, "highpass=f=65,equalizer=f=180:t=q:w=1.2:g=3"),  # 화자 2: 중저음 남성 톤
    (1.15, "highpass=f=110,equalizer=f=2800:t=q:w=1.2:g=2"),  # 화자 3: 밝은 고음 톤
    (0.88, "highpass=f=75,equalizer=f=300:t=q:w=1.0:g=2"),  # 화자 4: 차분한 중음 톤
)

_EN_CHAR_RE = re.compile(r"[A-Za-z]")
_KO_CHAR_RE = re.compile(r"[가-힣]")
_SPEAKABLE_CHAR_RE = re.compile(r"[가-힣A-Za-z0-9]")

# 사전 제작 4종 샘플 회의 녹음 메타데이터 + 대본 (scripts/generate_sample_meetings.py 공유)
SAMPLE_MEETING_SPECS: tuple[dict[str, Any], ...] = (
    {
        "filename": "sample_exhibition_meeting_2spk.wav",
        "title": "전시회 부스 발표 준비 회의 (2인)",
        "description": "결정사항 1건 · 담당자·마감일 포함 할 일 2건 · 전시 체험 기본 추천",
        "speakers": 2,
        "duration_hint": "약 29초",
        "utterances": [
            {
                "speaker": "김민수",
                "text": (
                    "안녕하세요. 이번 전시회 부스 발표 순서는 체험 시연을 먼저 보여주고 "
                    "마지막에 질의응답을 받기로 결정했습니다."
                ),
            },
            {
                "speaker": "이하늘",
                "text": (
                    "네, 동의합니다. 제가 이번 주 금요일까지 발표 자료와 "
                    "홍보 포스터 초안을 맡아서 정리하겠습니다."
                ),
            },
            {
                "speaker": "김민수",
                "text": (
                    "좋습니다. 그럼 저는 내일까지 체험 부스 안내 문구와 "
                    "진행 일정을 작성해서 공유하겠습니다."
                ),
            },
        ],
    },
    {
        "filename": "sample_univ_team_3spk.wav",
        "title": "대학생 조별과제 발표 회의 (3인)",
        "description": "3명 목소리 구분 · 자료 조사·발표 슬라이드·대본 역할 분담과 마감일 추출",
        "speakers": 3,
        "duration_hint": "약 37초",
        "utterances": [
            {
                "speaker": "김민수",
                "text": (
                    "오늘 조별과제 회의에서는 발표 주제를 친환경 캠퍼스 실천 방안으로 "
                    "최종 확정하기로 결정했습니다."
                ),
            },
            {
                "speaker": "이하늘",
                "text": (
                    "좋아요, 동의합니다. 제가 수요일까지 설문조사 통계 정리와 "
                    "발표 슬라이드 초안을 맡아서 작성하겠습니다."
                ),
            },
            {
                "speaker": "박서연",
                "text": (
                    "그럼 저는 목요일 오후까지 발표 대본을 정리하고 "
                    "참고 사례 이미지를 준비해서 공유하겠습니다."
                ),
            },
            {
                "speaker": "김민수",
                "text": (
                    "고맙습니다. 저는 이번 주 금요일까지 최종 자료 검토와 "
                    "리허설 시간 예약을 맡아서 진행하겠습니다."
                ),
            },
        ],
    },
    {
        "filename": "sample_planning_ineff_3spk.wav",
        "title": "신규 행사 기획 회의 · 삼천포 포함 (3인)",
        "description": (
            "반복 발언 · 갑자기 점심 파스타 삼천포 · 답변 없는 질문까지 비효율 탐지 테스트"
        ),
        "speakers": 3,
        "duration_hint": "약 37초",
        "utterances": [
            {
                "speaker": "김민수",
                "text": (
                    "이번 행사 안내에서 첫 화면에 체험 순서를 크게 보여주는 게 "
                    "가장 중요합니다."
                ),
            },
            {
                "speaker": "이하늘",
                "text": (
                    "맞아요, 이번 행사 안내에서 첫 화면에 체험 순서를 크게 보여주는 게 "
                    "가장 중요합니다."
                ),
            },
            {
                "speaker": "김민수",
                "text": (
                    "그래서 안내 표지판 글자 크기도 키워야 하고 행사장 동선 표시와 "
                    "스태프 교대 시간표도 오늘 회의에서 같이 정리해서 공유하겠습니다."
                ),
            },
            {
                "speaker": "이하늘",
                "text": "아 그런데 어제 먹은 점심 파스타 가게가 정말 맛있더라고요.",
            },
            {
                "speaker": "박서연",
                "text": "혹시 다음 주 화요일 리허설 장소는 몇 시부터 빌려 둔 건가요?",
            },
        ],
    },
    {
        "filename": "sample_en_global_2spk.wav",
        "title": "영어 글로벌 팀 회의 (2인 · English)",
        "description": "영어 2인 회의 자동 언어 인식 · 발언자 구분 · 할 일 추출 테스트용",
        "speakers": 2,
        "duration_hint": "약 21초",
        "utterances": [
            {
                "speaker": "Sarah",
                "text": (
                    "Hello everyone. Today we decided to launch the live caption "
                    "and translation feature next Monday."
                ),
            },
            {
                "speaker": "Alex",
                "text": (
                    "Sounds great. I will finish the English user guide "
                    "and presentation slides by this Friday."
                ),
            },
            {
                "speaker": "Sarah",
                "text": (
                    "Thank you. I will prepare the booth demo checklist "
                    "and share it with the team tomorrow."
                ),
            },
        ],
    },
)

SAMPLE_META_BY_FILENAME: dict[str, dict[str, Any]] = {
    spec["filename"]: {
        "filename": spec["filename"],
        "title": spec["title"],
        "description": spec["description"],
        "speakers": spec["speakers"],
        "duration_hint": spec["duration_hint"],
    }
    for spec in SAMPLE_MEETING_SPECS
}


def find_ffmpeg_binary() -> str | None:
    direct = shutil.which("ffmpeg")
    if direct:
        return direct
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            pkg_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
            if pkg_root.is_dir():
                for found in pkg_root.rglob("ffmpeg.exe"):
                    return str(found)
    return None


def _is_predominantly_english(text: str) -> bool:
    en_cnt = len(_EN_CHAR_RE.findall(text))
    ko_cnt = len(_KO_CHAR_RE.findall(text))
    return en_cnt >= 6 and ko_cnt == 0


def _synthesize_fallback_tone_wav(utterances: list[dict[str, str]]) -> bytes:
    """Windows SAPI/ffmpeg 미지원 환경(CI/Linux)용 결정적 멀티화자 합성 WAV."""
    freqs = (340.0, 220.0, 440.0, 280.0)
    speaker_map: dict[str, int] = {}
    frames = bytearray()
    sil_samples = int(TARGET_SR * 0.4)
    silence = b"\x00\x00" * sil_samples

    for idx, utt in enumerate(utterances):
        spk = str(utt.get("speaker") or f"화자 {idx + 1}").strip()
        if spk not in speaker_map:
            speaker_map[spk] = len(speaker_map)
        freq = freqs[speaker_map[spk] % len(freqs)]
        dur = max(0.5, min(2.0, len(str(utt.get("text") or "")) * 0.04))
        n_samples = int(TARGET_SR * dur)
        for i in range(n_samples):
            t = i / TARGET_SR
            val = int(0.22 * math.sin(2.0 * math.pi * freq * t) * 32767.0)
            frames.extend(val.to_bytes(2, "little", signed=True))
        if idx + 1 < len(utterances):
            frames.extend(silence)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(TARGET_SR)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def _wav_duration_sec(wav_bytes: bytes) -> float:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        sr = wf.getframerate() or TARGET_SR
        return round(wf.getnframes() / sr, 2)


def synthesize_meeting_wav(
    utterances: list[dict[str, Any]],
    *,
    output_path: Path | None = None,
    force_real: bool = False,
) -> tuple[bytes, float, int]:
    """임의 회의 대본을 다중 화자 16kHz Mono PCM WAV 로 합성한다.

    Returns:
        (wav_bytes, duration_sec, speaker_count)
    """
    cleaned: list[dict[str, str]] = []
    total_chars = 0
    speakable_total = 0
    for idx, u in enumerate(utterances[:MAX_SYNTH_UTTERANCES]):
        text = " ".join(str(u.get("text") or "").split())
        if not text:
            continue
        speakable_len = len(_SPEAKABLE_CHAR_RE.findall(text))
        if speakable_len < 2:
            continue
        spk = (
            " ".join(str(u.get("speaker") or f"발언자 {idx + 1}").split())[:24]
            or f"발언자 {idx + 1}"
        )
        if total_chars + len(text) > MAX_SYNTH_TOTAL_CHARS:
            break
        total_chars += len(text)
        speakable_total += speakable_len
        cleaned.append({"speaker": spk, "text": text})

    if not cleaned or speakable_total < 4:
        raise ValueError(
            "발음할 수 있는 한국어·영어 문장을 입력해 주세요 "
            "(이모지·기호·자음만으로는 회의 음성을 만들 수 없습니다)."
        )

    speaker_order: list[str] = []
    for item in cleaned:
        if item["speaker"] not in speaker_order:
            speaker_order.append(item["speaker"])
    speaker_count = len(speaker_order)

    fake_mode = (
        not force_real
        and os.environ.get("TEAMFLOW_AI_FAKE", "").strip().lower() in {"1", "true", "yes"}
    )
    ffmpeg_bin = find_ffmpeg_binary()
    if fake_mode or os.name != "nt" or not ffmpeg_bin:
        wav_bytes = _synthesize_fallback_tone_wav(cleaned)
        if output_path is not None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(wav_bytes)
        return wav_bytes, _wav_duration_sec(wav_bytes), speaker_count

    # Windows System.Speech 배치 합성 (단일 PowerShell 호출로 초고속 생성) + ffmpeg 피치 분리
    import json

    with tempfile.TemporaryDirectory(prefix="tf_synth_") as tmp_str:
        tmp_dir = Path(tmp_str)
        manifest_path = tmp_dir / "lines.json"
        items_payload = [
            {
                "idx": idx,
                "lang": "en" if _is_predominantly_english(item["text"]) else "ko",
                "text": item["text"],
                "raw_wav": str(tmp_dir / f"raw_{idx}.wav"),
            }
            for idx, item in enumerate(cleaned)
        ]
        manifest_path.write_text(
            json.dumps(items_payload, ensure_ascii=False), encoding="utf-8"
        )

        ps_script = tmp_dir / "synth.ps1"
        ps_script.write_text(
            "\n".join(
                [
                    "param([string]$ManifestPath)",
                    "Add-Type -AssemblyName System.Speech",
                    "$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer",
                    "$voices = $synth.GetInstalledVoices()",
                    "$koVoice = ($voices | Where-Object { "
                    "$_.VoiceInfo.Culture.Name -like 'ko*' "
                    "} | Select-Object -First 1).VoiceInfo.Name",
                    "$enVoice = ($voices | Where-Object { "
                    "$_.VoiceInfo.Culture.Name -like 'en*' "
                    "} | Select-Object -First 1).VoiceInfo.Name",
                    "$synth.Rate = 0",
                    "$items = Get-Content -Raw -Encoding UTF8 $ManifestPath | ConvertFrom-Json",
                    "foreach ($it in $items) {",
                    "  if ($it.lang -eq 'en' -and $enVoice) { $synth.SelectVoice($enVoice) }",
                    "  elseif ($koVoice) { $synth.SelectVoice($koVoice) }",
                    "  $synth.SetOutputToWaveFile($it.raw_wav)",
                    "  $synth.Speak([string]$it.text)",
                    "}",
                    "$synth.Dispose()",
                ]
            ),
            encoding="utf-8",
        )

        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ps_script),
                str(manifest_path),
            ],
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        if proc.returncode != 0:
            err_tail = (proc.stderr or "").strip()[:160]
            raise RuntimeError(f"로컬 음성 합성에 실패했습니다: {err_tail}")

        # 각 화자 프로파일에 맞춰 피치/음색 분리 + 16kHz Mono 정규화
        sil_wav = tmp_dir / "sil.wav"
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"anullsrc=r={TARGET_SR}:cl=mono",
                "-t",
                "0.65",
                "-c:a",
                "pcm_s16le",
                str(sil_wav),
            ],
            capture_output=True,
            timeout=15,
            check=True,
        )

        concat_inputs: list[Path] = []
        for idx, item in enumerate(cleaned):
            raw_path = tmp_dir / f"raw_{idx}.wav"
            norm_path = tmp_dir / f"norm_{idx}.wav"
            spk_slot = speaker_order.index(item["speaker"])
            pitch, eq_filter = _SPEAKER_PROFILES[spk_slot % len(_SPEAKER_PROFILES)]
            if abs(pitch - 1.0) > 0.01:
                tempo = round(1.0 / pitch, 4)
                af = (
                    f"aresample={TARGET_SR},"
                    f"asetrate={round(TARGET_SR * pitch)},"
                    f"aresample={TARGET_SR},"
                    f"atempo={tempo},{eq_filter}"
                )
            else:
                af = f"aresample={TARGET_SR},{eq_filter}"
            subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-i",
                    str(raw_path),
                    "-af",
                    af,
                    "-ar",
                    str(TARGET_SR),
                    "-ac",
                    "1",
                    "-c:a",
                    "pcm_s16le",
                    str(norm_path),
                ],
                capture_output=True,
                timeout=20,
                check=True,
            )
            concat_inputs.append(norm_path)
            if idx + 1 < len(cleaned):
                concat_inputs.append(sil_wav)

        out_wav = tmp_dir / "meeting.wav"
        if len(concat_inputs) == 1:
            wav_bytes = concat_inputs[0].read_bytes()
        else:
            cmd = [ffmpeg_bin, "-y"]
            for inp in concat_inputs:
                cmd.extend(["-i", str(inp)])
            streams = "".join(f"[{i}:a]" for i in range(len(concat_inputs)))
            cmd.extend(
                [
                    "-filter_complex",
                    f"{streams}concat=n={len(concat_inputs)}:v=0:a=1[out]",
                    "-map",
                    "[out]",
                    "-ar",
                    str(TARGET_SR),
                    "-ac",
                    "1",
                    "-c:a",
                    "pcm_s16le",
                    str(out_wav),
                ]
            )
            subprocess.run(cmd, capture_output=True, timeout=30, check=True)
            wav_bytes = out_wav.read_bytes()

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(wav_bytes)
    return wav_bytes, _wav_duration_sec(wav_bytes), speaker_count
