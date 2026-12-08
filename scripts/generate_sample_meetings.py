#!/usr/bin/env python3
"""임의 회의 녹음 샘플 WAV 4종 일괄 생성 스크립트.

사용법:
  .venv/Scripts/python.exe -X utf8 scripts/generate_sample_meetings.py

생성 위치:
  - showcase/backend/samples/*.wav (체험관 AI-01 · 코스 01 내장 샘플 & 다운로드용)
  - 모든 .wav 파일은 .gitignore 대상이므로 저장소 용량을 오염시키지 않습니다.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from showcase.backend.meeting_synth import (  # noqa: E402
    SAMPLE_MEETING_SPECS,
    synthesize_meeting_wav,
)


def main() -> None:
    samples_dir = ROOT / "showcase" / "backend" / "samples"
    samples_dir.mkdir(parents=True, exist_ok=True)
    for spec in SAMPLE_MEETING_SPECS:
        target = samples_dir / spec["filename"]
        _, dur, spk_cnt = synthesize_meeting_wav(
            spec["utterances"], output_path=target, force_real=True
        )
        size_kb = target.stat().st_size / 1024
        print(f"[OK] {target.name} ({dur:.1f}s · {spk_cnt}명 · {size_kb:.0f} KB) — {spec['title']}")


if __name__ == "__main__":
    main()
