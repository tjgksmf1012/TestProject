# 30. 로컬 RTX 4090 GPU · 실시간 자막/번역 · 독립형 AI Showcase Studio 아키텍처

> 최종 갱신: 2026-12-07 · Vercel 클라우드 배포 제거 및 로컬 RTX 4090 PC 서버 단일화 반영

---

## 1. 2-앱 + 공유 GPU 허브 아키텍처

이 저장소는 **실사용 협업 플랫폼**과 **독립형 AI 체험·시연 프로그램**을 완전히 분리하되, 두 프로그램이 로컬 RTX 4090(24 GB VRAM)을 중복 로드하지 않도록 단일 GPU 추론 허브를 공유합니다.

| 구성 요소 | 경로 | 포트 | 데이터 저장소 | 역할 |
|---|---|---:|---|---|
| **TeamFlow 실사용 앱** | `backend/` · `webapp/` · `frontend/` | `8811` | `data/teamflow.db` + AES-GCM 로컬 오디오 | 실제 팀 프로젝트 협업·WebRTC 회의·실시간 자막/번역·칸반·기여도 |
| **TeamFlow AI Showcase Studio** | `showcase/backend/` · `showcase/frontend/` | `8820` | `data/showcase.db` + 24시간 TTL 임시 오디오 | 9개 실모델 AI 체험·벤치마크 스튜디오 (실사용 DB와 100% 물리 분리) |
| **공유 로컬 GPU AI 허브** | `packages/teamflow_ai/` | `8830` | 인메모리 `ModelRegistry` (유휴 TTL 자동 언로드) | 스트리밍 자막 · 번역 · 임베딩 · 파일 전사/화자분리 · LLM 추론 단일 창구 |

---

## 2. Zoom 스타일 실시간 자막 · 실시간 번역

- **엔드포인트**: `WS /api/meetings/{meeting_id}/captions` (CSWSH Origin 검증 · 세션 쿠키 인증 · 프로젝트 구성원 권한 검증)
- **화자 분리 지연 0ms**: 온라인 통화에서는 참여자 각자의 인증된 WebSocket 세션이 곧 화자(`speaker_id`, `speaker_name`)입니다.
- **오디오 스트리밍**: 브라우저 `AudioContext` 16kHz Mono PCM16 250ms 프레임 → Silero VAD(무음/환각 차단) → `faster-whisper large-v3-turbo` (`CTranslate2` FP16/CUDA) → `caption.partial` / `caption.final` 브로드캐스트.
- **온디맨드 팬아웃 번역**: 방 참여자들이 선택한 번역 언어(`target_lang`)의 합집합만 문장당 언어별 1회 번역합니다. 번역을 켠 참여자가 없으면 번역 GPU 호출은 0회입니다.
  - RTX 4090 실측: 캐시된 `Qwen/Qwen2.5-3B-Instruct` bf16 기준 워밍업 후 문장당 **~337ms** (용어집 주입 지원). `TranslateGemma-4B` · `NLLB-200` 선택 가능.
- **법적·윤리 가드레일 (`docs/07`)**: 실시간 자막은 기본 메모리 스트림 전용(휘발성)이며 동의 없는 영구 저장을 수행하지 않습니다.

---

## 3. 실용 AI 확장 5선 (기여도 4대 불변식 100% 준수)

1. **실시간 자막 + 실시간 다국어 번역** (`CallStageModal` 하단 자막 바 + `실시간 자막` 탭 + SRT 저장)
2. **크로스-미팅 시맨틱 검색 & 근거 Q&A** (`POST /api/projects/{id}/search/qa`, `Search.tsx`, `BAAI/bge-m3` + `#발화ID` 근거 링크, 근거 없으면 미답변)
3. **한국어 13종 발화유형 신경망 분류** (`packages/teamflow_ai/intelligence.py`, 규칙 기준선 + 로컬 Qwen2.5 Few-shot)
4. **회의 전 30초 브리핑** (`GET /api/projects/{id}/pre-meeting-brief`, `Lobby.tsx` + `CallStageModal` 입장 전 화면)
5. **채팅→업무 초안 자동 채우기 & 기존 칸반 중복 경고** (`POST /api/projects/{id}/chat-to-task/draft`, `ChatWorkspace.tsx` — 사람 확인 후 수동 등록)

> 사람에 대한 AI 자동 채점·순위·감정/태도 평가는 기여도 4대 불변식 및 윤리 기준에 따라 도입하지 않습니다.

---

## 4. 독립형 AI Showcase Studio 기능정의서 요약 (`showcase/`)

- **AI-01 파일 전사 · 화자분리** (`POST /api/showcase/stt/file`): `faster-whisper` / `Qwen3-ASR-1.7B` + `pyannote 3.1`, SRT/MD/JSON 내보내기, 회의 분석 원클릭 연동
- **AI-02 실시간 마이크 자막·번역** (`WS /api/showcase/ws/live-caption`): 실시간 파형 캔버스 + 대형 이중 자막 스테이지 + 지연시간(`ms`) 표시
- **AI-03 AI 번역 · 용어집 · 엔진 비교** (`POST /api/showcase/translate`, `/compare`): `Qwen2.5-3B` vs `NLLB-200` vs `TranslateGemma-4B` 나란히 비교
- **AI-04 회의 종합 분석** (`POST /api/showcase/analyze/meeting`): 요약·결정·근거 연결 업무 후보·미해결·하이라이트
- **AI-05 한국어 13종 발화 분류** (`POST /api/showcase/analyze/utterance-types`)
- **AI-06 비효율 회의 탐지** (`POST /api/showcase/analyze/inefficiency`): 규칙 vs `bge-m3` 시맨틱 비교
- **AI-07 시맨틱 근거 Q&A** (`POST /api/showcase/search/ask`)
- **AI-08 회의 전 브리핑 & 채팅→업무 초안** (`POST /api/showcase/brief/pre-meeting`, `/draft/chat-to-task`)
- **AI-09 RTX 4090 GPU · 벤치마크 모니터** (`GET /api/showcase/gpu/status`, `POST /gpu/unload`, `GET /runs`)

---

## 5. 외부 Cloudflare DNS 전환 및 Vercel 프로젝트 정리 절차

코드베이스의 Vercel 설정(`vercel.json`, `api/`, `storage/blob.py` 등)은 완전 제거되었습니다. 외부 도메인을 로컬 RTX 4090 서버로 최종 전환하려면 아래 3단계를 수행하세요:

1. **Cloudflare Tunnel 확인**: 로컬 PC에서 `cloudflared tunnel list`로 `teamflow` 터널 ID를 확인하고 `start_live.bat` 실행.
2. **Cloudflare DNS 전환**: Cloudflare 대시보드에서 `teamflow-ai.stream` 및 `www.teamflow-ai.stream`의 기존 Vercel A/CNAME(`vercel-dns-017.com`) 레코드를 `<tunnel-id>.cfargotunnel.com` 프록시 CNAME으로 교체.
3. **Vercel 프로젝트 삭제**: Vercel 대시보드에서 기존 프로젝트의 GitHub 연동을 해제·삭제해 푸시 시 불필요한 클라우드 빌드를 중단.
