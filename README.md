# TeamFlow AI

> AI 기반 팀 프로젝트 협업 및 회의 리뷰 통합 플랫폼 — 로컬 RTX 4090 GPU 전용 서버 운영
> 회의·실시간 자막에서 나온 결정을 실제 업무와 근거 기반 기여 기록까지 연결한다.

**현재 상태: 로컬 RTX 4090 GPU 상시 서버(Cloudflare Tunnel) + 실사용 웹/PC 앱(Electron) + 독립형 AI Showcase Studio 2-앱 아키텍처 완료.**
- **실사용 TeamFlow 웹앱**: [https://teamflow-ai.stream/app/](https://teamflow-ai.stream/app/) · 로컬 `http://127.0.0.1:8811/app`
- **독립 AI Showcase Studio**: `http://127.0.0.1:8820` (`scripts/ops/start_showcase.bat` 또는 `watchdog.py --with-showcase`)
- **공유 로컬 GPU AI 허브**: `http://127.0.0.1:8830` (`packages/teamflow_ai/hub_server.py`)
- **상세 아키텍처 & 운영 문서**: **[docs/30 로컬 GPU·실시간 자막·AI Showcase 가이드](docs/30-로컬-GPU-실시간자막-및-AI-Showcase.md)** · **[docs/29 종합 QA 전수점검 보고서](docs/29-종합-QA-전수점검-보고서.md)**

> **핵심 제공 기능 (로컬 RTX 4090 · 외부 유료 AI API 0원)**
> - **Zoom 스타일 실시간 자막 · 실시간 다국어 번역**: 온라인 WebRTC 회의(`CallStageModal`)에서 `CC 자막` 토글 및 참여자별 번역 언어(`한·영·일·중·스페인어·프랑스어·독일어·베트남어`) 개별 구독, 온디맨드 팬아웃 번역, 메모리 스트림 전용(동의 없는 영구 저장 금지), 로컬 SRT 저장 지원.
> - **온라인 멀티트랙 & 오프라인 대면 1기기 회의**: 온라인은 WebRTC 음성·영상·화면 공유 + 개별 동의·각자 트랙 녹음, 오프라인은 현장 1기기 녹음 후 익명 `"사람 1"`, `"사람 2"` 라벨 자동 분류 및 일괄 배정을 지원합니다.
> - **실용 AI 어시스트 (기여도 4대 불변식 100% 준수)**:
>   - 통합 검색 내 **크로스-미팅 시맨틱 근거 Q&A** (`BAAI/bge-m3` + `#발화ID` 근거 링크, 근거 없으면 미답변)
>   - 회의 로비·입장 전 **30초 안건 브리핑** (이전 미해결 쟁점·예정 안건·기한 경과 업무 3줄 요약)
>   - 채팅 `칸반 업무로 등록` 시 **제목·마감일·담당자 초안 자동 채우기 + 기존 칸반 업무 시맨틱 중복 경고** (항상 사람 확인 후 등록)
> - **독립형 TeamFlow AI Showcase Studio (`showcase/`)**: 실사용 앱에서 시연 요소·가짜 목업을 완전히 분리하고, 파일 전사/화자분리·실시간 마이크 자막·번역 엔진 비교·회의 분석·13종 발화 분류·비효율 탐지·시맨틱 Q&A·GPU VRAM 모니터까지 9개 실모델 체험 랩을 별도 DB(`data/showcase.db`)로 제공합니다.

이 저장소는 "무엇을 어떻게 만들 것인가"를 검증·기록하고, 검증된 것부터 코드로 옮기는 곳입니다.

---

## 무엇을 만드는가

대학생 팀 프로젝트에서 **회의·채팅 → 업무 → 수행·일정 준수**를 자동으로 연결하고,
그 연결을 근거로 팀원별 기여도와 프로젝트 위험을 **설명 가능한 형태로** 보여주는 웹 플랫폼.

```
회의 녹음 → 화자별 회의록 → "민수가 금요일까지 로그인 API 구현" 업무 추출
        → 사람이 승인(또는 채팅에서 '업무로' 전환) → 칸반 등록 · 완료 · 일정 준수
        → 기여도 화면에 근거와 함께 반영
```

**핵심 제약**: 외부 생성형 AI API를 쓰지 않습니다. 오픈 웨이트 모델을 자체 인프라에서 서빙합니다.
(API를 안 쓰는 것과 생성형 AI를 안 쓰는 것은 다릅니다 — 이 구분이 프로젝트의 포지셔닝입니다.)

---

## 먼저 읽을 것 — 결론 11가지

1. **방향 자체는 타당합니다.** LLM을 처음부터 학습시키는 건 비추천이고,
   오픈 웨이트 모델 + 규칙 기반 계산 조합이 맞습니다.

2. **ASR 기본값은 Whisper가 아니라 `Qwen3-ASR-1.7B`입니다.**
   Apache 2.0, Whisper-large-v3 상회, 타임스탬프 내장, 공식 vLLM 툴킷 제공.
   Whisper는 한국어 CER 11.13%(KsponSpeech Eval-Other)로 열세입니다.

3. **EXAONE 4.0은 NC(비상업) 라이선스입니다.** 졸업작품·연구·교육은 명시적 허용,
   **창업·유료화는 불가.** 상업화 가능성을 남기려면 Qwen3(Apache 2.0)를 쓰세요.
   → 이게 [Q2](docs/archive/10-열린-질문.md)에서 가장 먼저 정해야 할 것입니다.

4. **10~16GB 어느 쪽이든 ASR + 화자분리 + LLM을 동시에 못 올립니다.**
   튜닝 문제가 아니라 아키텍처 문제입니다. 순차 적재 + GPU 배타 락이 필수입니다.

5. **화자 분리 정확도에 서비스를 걸지 마세요.**
   DER 17~20%가 그대로 기여도 오차가 됩니다.
   → **팀원별 개별 기기 멀티트랙 녹음**이 이 프로젝트에서 가장 가치 있는 설계 결정입니다.
   가장 어려운 AI 문제를 엔지니어링 문제로 치환합니다.

6. **개발 머신은 중급 GPU 10~16GB + RAM 32GB입니다.**
   원본 대화의 "RTX 5080" 전제는 사실이 아니었고, 오히려 다행입니다 — Ampere/Ada 세대는
   PyTorch stable이 그냥 동작합니다. 그리고 **RAM 32GB 덕에 LLM을 CPU로 내리는 게 1순위 전략**이
   되어 VRAM 압박이 사라집니다. 하드웨어 진단: `python3 scripts/check_env.py`

7. **JSON 출력은 프롬프트가 아니라 디코딩으로 강제하세요.**
   vLLM + xgrammar guided decoding이면 스키마 이탈이 원리적으로 불가능합니다.
   이 결정 하나로 소형 모델의 실용성이 달라집니다.

8. **기여도 점수를 저장하지 말고 재계산하세요.**
   `점수 = f(불변 이벤트 로그, 가중치 버전, 역할)`.
   그래야 "왜 이 점수인가"에 답할 수 있고, 가중치를 바꿔도 과거가 오염되지 않습니다.

9. **단일 점수를 띄우지 마세요.** 구간 추정 + 신뢰도 + 근거 링크 + 사람의 최종 확정.
   그리고 **순위·리더보드는 만들지 마세요.**

10. **범위가 과다합니다.** 제안서 12장이 "직접 학습은 1~2개"라고 스스로 정했는데
    나머지 장이 이를 지키지 않습니다. **직접 학습 1개(발언 유형 분류)로 줄이세요.**

11. **전체를 0원으로 만들 수 있습니다.** 실제 반복 비용은 전기료뿐입니다.
    다만 함정이 4개 있습니다 — CATME는 유료, MinIO는 아카이브됨,
    멀티트랙 녹음에는 HTTPS가 필수(무료 해결책 있음), 모바일 앱은 만들지 말 것.
    → [11번 문서](docs/archive/11-비용-제로-구성.md)

---

## 문서

| 문서 | 내용 |
|---|---|
| [00. 이 프로그램은 무엇인가](docs/00-이-프로그램은-무엇인가.md) | **비개발자용 설명** — 무엇을 하는 도구인지, 왜 이렇게 만들었는지 ⭐ **여기부터** |
| [30. 로컬 GPU · 실시간 자막 · AI Showcase](docs/30-로컬-GPU-실시간자막-및-AI-Showcase.md) | **최신 2-앱 아키텍처, RTX 4090 VRAM 예산, 실시간 자막/번역, Showcase 기능정의서·DB·DNS 전환 가이드** ⭐ |
| [02. 모델 선정과 VRAM 예산](docs/02-모델-선정과-VRAM-예산.md) | 오픈 웨이트 모델 선정 및 VRAM 티어 구성 |
| [03. 시스템 아키텍처](docs/03-시스템-아키텍처.md) | FastAPI 백엔드, GPU 배타 락, GitHub App |
| [04. 회의 처리 파이프라인](docs/04-회의-처리-파이프라인.md) | 멀티트랙 녹음, ASR/화자 파이프라인, 출력 스키마 |
| [05. 기여도 산정 설계](docs/05-기여도-산정-설계.md) | 조작 저항성, 역할별 가중치, 출력 형식, 4대 불변식 |
| [06. 데이터 모델](docs/06-데이터-모델.md) | 스키마 + 재계산 구조 + 법적 요구사항 반영 |
| [07. 법적·윤리 요구사항](docs/07-법적-윤리-요구사항.md) | 통신비밀보호법 · 개인정보보호법 · 윤리 제약 |
| [09. 리스크와 검증 실험](docs/09-리스크와-검증-실험.md) | 검증 실험 및 위험 등록부 |
| [13. 화면 구조 (IA)](docs/13-화면-구조.md) | 화면 구조 및 각 화면의 책임 |
| [18. 사용설명서](docs/18-사용설명서.md) | **처음 여는 사람용** — 주요 화면 안내 ⭐ |
| [20. 요구사항 대조](docs/20-요구사항-대조.md) | **「요구사항 정의서」의 요구 ID 를 지금 코드와 하나씩 대조** ⭐ |
| [21. 데스크톱 셸(Electron)](docs/21-데스크톱-셸-Electron.md) | **PC 앱** — Electron 데스크톱 셸 설계 |
| [17. 결함 기록](docs/17-결함-기록.md) | 만들면서 찾은 조용한 결함 **412건** — 재현 방법과 되돌림 확인 |
| [28. 인수인계 (2026-12)](docs/28-인수인계-2026-12.md) | 2026-12 인수인계 기록 |
| [29. 종합 QA 전수점검 보고서](docs/29-종합-QA-전수점검-보고서.md) | **10대 영역 전수 점검 및 수정·검증 결과** ⭐ |
| [과거 기록 아카이브](docs/archive/) | 초기 제안서·사실검증·MVP 로드맵·디자인 감사·베타 QA 기록 보관 |

---

## 구현 현황

결정(Q1~Q10)은 [10번 문서](docs/archive/10-열린-질문.md) 하단에 확정 기록해 두었습니다.
GPU 없이 **완전히 검증 가능한 부분**부터 코드로 옮기고 있습니다.

| 영역 | 상태 | 위치 |
|---|---|---|
| 기여도 이벤트 모델 | ✅ | `backend/teamflow/contribution/events.py` |
| diff 필터 (조작 저항성 핵심) | ✅ | `backend/teamflow/contribution/diff_filter.py` |
| GitHub 이벤트 정규화 | ✅ | `backend/teamflow/contribution/github_ingest.py` |
| 역할별 가중치 프로파일 | ✅ | `backend/teamflow/contribution/profiles.py` + `PATCH /api/projects/{id}/members/me` + 프로젝트 화면 |
| 신뢰도·조정범위 계산 | ✅ | `backend/teamflow/contribution/confidence.py` |
| **측정 불가 처리 (0점과 구분)** | ✅ | `backend/teamflow/contribution/scoring.py` |
| 기여도 산정 엔진 | ✅ | `backend/teamflow/contribution/scoring.py` |
| DB 스키마 (35개 테이블) | ✅ | `backend/teamflow/db/models.py` |
| **조작 저항성 테스트** | ✅ **11 시나리오 · 24 케이스** | `backend/tests/test_anti_gaming.py` |
| 환경 진단 스크립트 | ✅ | `scripts/check_env.py` |
| LLM 출력 스키마 (guided decoding) | ✅ | `backend/teamflow/meeting/schema.py` |
| 환각 방어 (근거 발화 검증) | ✅ | `backend/teamflow/meeting/validation.py` |
| 담당자·마감일 해석 (한국어) | ✅ | `backend/teamflow/meeting/resolve.py` |
| **회의→후보→승인→칸반 흐름** | ✅ **11주차 게이트** | `backend/teamflow/meeting/approval.py` |
| **FastAPI 앱 + 통합 테스트** | ✅ | `backend/teamflow/api/main.py` |
| **GitHub 웹훅 (HMAC 서명 검증)** | ✅ | `backend/teamflow/github/webhook.py` |
| **GitHub 연결 진단** (배달이 오는지·이름 오타·팀원 계정) | ✅ | `backend/teamflow/github/connection.py` |
| **업무 ↔ PR 연결** (확정/추정 구분·근거 표시) | ✅ | `backend/teamflow/github/linking.py` |
| **발언 유형 분류** (13라벨·규칙 기준선·확신 하한) | ✅ | `backend/teamflow/meeting/utterance_types.py` |
| **회의 발화 → 기여 이벤트** | ✅ | `backend/teamflow/services/meeting_contribution_service.py` |
| **통화 시그널링** (인증·중계 규칙·메시 상한) | 🟡 서버만, 실측 불가 | `backend/teamflow/call/` |
| 기여도 재계산 서비스 | ✅ | `backend/teamflow/services/scoring_service.py` |
| docker-compose (pg/redis/api/worker/llm) | ✅ | `docker-compose.yml` |
| **Dockerfile (api·gpu, ffmpeg 포함)** | ⚠️ 빌드 미검증 | `docker/` |
| **Alembic 마이그레이션** | ✅ 35개 테이블 | `backend/migrations/` |
| GPU 배타 락 (TTL·소유권 검증) | ✅ | `backend/teamflow/jobs/gpu_lock.py` |
| **보존기간 삭제 잡** (법적 요구사항) | ✅ | `backend/teamflow/jobs/retention.py` |
| **멀티트랙 정렬 (GCC-PHAT)** | ✅ | `backend/teamflow/audio/multitrack.py` |
| **누출 제거 · 주화자 판정 · 동시발언** | ✅ | 〃 |
| **오디오·영상 융합 화자 판정** | ✅ | `backend/teamflow/video/speaker.py` |
| 얼굴 ↔ 팀원 매칭 (임계값·모호성 처리) | ✅ | 〃 |
| Active Speaker Detection 모델 | ⬜ | 인터페이스 확정, Light-ASD 연동 예정 |
| **회의 처리 파이프라인 오케스트레이션** | ✅ | `backend/teamflow/pipeline/` |
| **Celery 앱 · 태스크 · beat 스케줄** | ✅ | `backend/teamflow/tasks/` |
| 오디오 로더 (WAV, 경로 탈출 차단) | ✅ | `backend/teamflow/pipeline/runtime.py` |
| LLM 클라이언트 (Transformers / vLLM / llama.cpp) | ✅ Transformers 실제 합성 회의 검증 / 나머지 서버는 별도 검증 | `backend/teamflow/meeting/llm.py` |
| ASR·화자분리 **모델 구현** | ⬜ | 인터페이스 확정, 실제 GPU 머신에서 |
| **서버 시각 동기화 (NTP 방식)** | ✅ | `frontend/src/lib/recording/clock.ts` + `GET /api/time` |
| **트랙 공백 탐지 · 커버리지 판정** | ✅ | `frontend/src/lib/recording/timeline.ts` |
| **청크 업로드 큐 (재시도·재개·백프레셔)** | ✅ | `frontend/src/lib/recording/upload-queue.ts` |
| **녹음 세션 상태 머신 (동의 게이트)** | ✅ | `frontend/src/lib/recording/session.ts` |
| 캡처 제약 검증 (AGC·잡음억제 해제 확인) | ✅ | `frontend/src/lib/recording/capture.ts` |
| 녹음 클라이언트 조립 | ✅ | `frontend/src/lib/recording/client.ts` |
| **청크 업로드 API** (멱등 PUT · 재개 · 동의 게이트) | ✅ | `backend/teamflow/api/main.py` |
| 청크 파일 저장 (원자적 쓰기 · 경로 고정) | ✅ | `backend/teamflow/audio/chunk_store.py` |
| 트랙 품질 기록 (커버리지·공백·캡처 경고) | ✅ | `backend/teamflow/services/recording_service.py` |
| **트랙 재조립 — 공백 무음 패딩** | ✅ | `backend/teamflow/audio/assembly.py` |
| 청크 → 정렬된 트랙 로더 | ✅ | `backend/teamflow/pipeline/runtime.py` |
| **청크 디코더 (FFmpeg)** | ⚠️ 명령·오류처리만 검증 | `backend/teamflow/audio/decode.py` |
| HTTP 전송기 (시각 헤더·캐시 금지) | ✅ | `frontend/src/lib/recording/browser-adapter.ts` |
| 브라우저 미디어 어댑터 (getUserMedia/MediaRecorder) | ✅ 실제 Chromium 청크·3인 120초 동시 녹음 및 끊김 복귀 | 〃 |
| **실기기 녹음 테스트 페이지** (실험 5용) | ✅ | `frontend/src/demo/`, `frontend/public/` |
| 타입 검사 (`tsc --noEmit`, strict) | ✅ | `frontend/tsconfig.json` |
| **업무 후보 승인 화면** | ✅ | `frontend/src/lib/review/`, `frontend/public/review.html` |
| 팀원 명단 API (승인 화면용) | ✅ | `backend/teamflow/api/main.py` |
| **녹음 종료 → 회의 처리 큐잉** | ✅ | `backend/teamflow/tasks/dispatch.py` |
| 녹음 방식별 로더 선택 (모드 A/B) | ✅ | `backend/teamflow/pipeline/runtime.py` |
| **동의 제출·철회 API + 3중 게이트** | ✅ | `backend/teamflow/services/recording_service.py` |
| **프로젝트·회의 생성 API** | ✅ | `backend/teamflow/api/main.py` |
| **시연 데이터 + 가짜 ASR** | ✅ | `scripts/seed_demo.py`, `ASR_BACKEND=fake` |
| 화면·API 한 오리진 (StaticFiles 마운트) | ✅ | `backend/teamflow/api/main.py` |
| **회의 로비 화면** (동의·트랙 상태·강제 종료) | ✅ | `frontend/src/lib/lobby/`, `public/lobby.html` |
| **회의 요약·경고·정렬값 저장** | ✅ | `backend/teamflow/tasks/meeting_tasks.py` |
| **로그 설정** (text/json, 개인정보 차단) | ✅ | `backend/teamflow/logging_config.py` |
| **인증·세션** (scrypt · 세션 쿠키 · 구성원 확인) | ✅ | `backend/teamflow/auth/`, `services/auth_service.py` |
| **기여도 화면** (구간·근거·측정 불가 표시, 순위 없음) | ✅ | `frontend/src/lib/contribution/`, `public/contributions.html` |
| **칸반 화면 + 업무 API** (회의 근거 표시) | ✅ | `frontend/src/lib/kanban/`, `public/kanban.html` |
| **첫 화면** (내 프로젝트·회의·다음 할 일) | ✅ | `frontend/src/lib/home/`, `public/home.html` |
| **화면 간 이동** (막다른 길 없음) | ✅ | `frontend/src/lib/nav/`, [docs/13](docs/13-화면-구조.md) |
| **좁은 폭까지 견디는 판형 + 앱 설치(PWA)** | ✅ | `frontend/public/app.css`·`sw.js` — 폰 지원이 아니라 **창 반쪽·확대 200%·터치 노트북**을 위한 것 |
| **데스크톱 앱** (Electron) | 🟡 **Phase 2·4** — 창이 뜨고, 화면 열여섯 장이 그대로 돌고, 청크가 디스크에 앉고(업로드를 포기해도 소리를 안 잃음), **녹음 중에는 절전을 막고**(화면을 꺼도 녹음이 이어짐), **끊겼다 이어지면 이미 올라간 청크를 건너뜁니다**. 시스템 오디오(Phase 3)와 패키징·서명(Phase 6)은 **아직 없습니다** | `frontend/electron/`, [docs/21](docs/21-데스크톱-셸-Electron.md) |
| ~~안드로이드 셸~~ | ⛔ **접었습니다** — 실기기가 없고 `gradlew` 조차 없어 **빌드 자체가 불가능**했습니다 | [docs/14](docs/archive/14-모바일.md) 머리말 |
| **브라우저 통화로 회의** (WebRTC 메시 5명 · 헤드폰 확인) | ✅ 같은 기기 3인 통화로 확인 / **실제 네트워크는 미검증** | `backend/teamflow/call/`, `frontend/src/lib/call/`, `public/call.html` |
| **PC 화면** (48rem↑ 상단 탭·칸반 3열 가로) | ✅ | `frontend/public/app.css`, [docs/15](docs/archive/15-PC-우선-방향.md) §4.7 |
| **GitHub 백필·웹훅·PR 연동** *(현재 제품 UI·자동 수집 제거, 백엔드 모듈만 보존)* | ➖ | `backend/teamflow/github/` |
| 프로젝트 만들기·회의 열기·팀 관리 **화면** | ✅ | `public/home.html`(만들기·초대코드 참가), `webapp/src/screens/` |
| **업무 완료 → 기여 이벤트** (마감 준수 포함) | ✅ | `backend/teamflow/services/task_service.py` |
| **팀 채팅** (`#채널` · `@이름` 멘션 · 이미지·파일 첨부 · 메시지 `업무로` 칸반 전환) | ✅ | `backend/teamflow/chat/attachments.py`, `backend/teamflow/services/message_service.py`, `webapp/src/components/ChatWorkspace.tsx` |
| **회의 핵심 구간 · 이메일 초대 · 외부 캘린더(.ics)** | ✅ | `backend/teamflow/meeting/highlights.py`, `backend/teamflow/mail/smtp.py`, `backend/teamflow/calendar_ics.py`, `scripts/verify_release_readiness.py` |
| **보고서** (회의록·주간·최종 · 글자로 내보내기) | ✅ | `backend/teamflow/reports/`, `services/report_service.py`, `public/reports.html` |

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
LOCAL_PROCESSING=false .venv/bin/python -m pytest backend/tests -q
.venv/bin/ruff check backend
python3 scripts/check_env.py                     # 하드웨어 진단

npm --prefix frontend test                       # 설치 불필요 — 개수는 명령이 셉니다
npm --prefix frontend ci && npm --prefix frontend run typecheck
.venv/bin/python scripts/make_icons.py           # 앱 아이콘 (stdlib 만 씀)

TEAMFLOW_SERVER_URL=http://127.0.0.1:8811/app/ \
  npm --prefix frontend run desktop               # 데스크톱 앱 — docs/21

cp .env.example .env                             # 시크릿 채우기
docker compose up -d postgres redis              # 인프라
DATABASE_URL=... .venv/bin/alembic upgrade head   # 스키마 생성

docker compose --profile app --profile llm up -d  # 앱 + LLM
```

### 원클릭 서비스 기동 및 접속

```bat
:: 1) 실사용 TeamFlow + 공유 GPU 허브 + Cloudflare Tunnel 기동
start_live.bat

:: 2) 실사용 + 독립 AI Showcase Studio 동시 기동
.venv\Scripts\python.exe -X utf8 scripts\watchdog.py --force --with-showcase

:: 3) 독립 AI Showcase Studio 단독 기동
scripts\ops\start_showcase.bat
```
기존 Python 환경·AI 모델·Cloudflare `teamflow` 터널 설정이 준비돼 있어야 합니다.
워치독은 공유 GPU 허브(`:8830`), 실사용 서버(`:8811`, `data/teamflow.db`), 회의·유지보수 워커, Cloudflare 터널을 통합 감시합니다.

- 🌐 **실사용 웹앱 (외부)**: [https://teamflow-ai.stream/app/](https://teamflow-ai.stream/app/)
- 💻 **실사용 웹앱 (로컬)**: [http://127.0.0.1:8811/app](http://127.0.0.1:8811/app)
- 🧪 **독립 AI Showcase Studio (로컬)**: [http://127.0.0.1:8820](http://127.0.0.1:8820) (`data/showcase.db` 완전 분리)
  - `/app/login` — Google 공식 OAuth 2.0 및 이메일 로그인
  - `/app/` — 프로젝트 홈 대시보드 & 3단계 온보딩 가이드
  - `/app/project/:id/chat` — 팀 채팅 채널 · `@이름` 멘션 · 메시지 `업무로` 칸반 전환
  - `/app/meeting/:id/lobby` — 회의 로비·트랙 상태·본인의 개별 녹음 동의
  - `/app/meeting/:id/review` — AI 회의 검토·담당자·마감·원문 근거 확인
  - `/app/project/:id/kanban` — 칸반 보드 (근거 인라인 미리보기 모달 지원)
  - `/app/project/:id/contributions` — 기여도 분석 및 팀 합의 (실시간 잔여 합계 배지)
  - `/app/project/:id/calendar` — 팀 일정 달력 (회의 예약·일정 변경·마감 일람)
  - `/app/project/:id/activity` — 팀 활동 기록 감사 로그 (읽기 전용 · 기여도 반영 여부)
  - `/app/project/:id/search` — 프로젝트 통합 검색 (채팅·회의·업무·일정)
  - `/app/project/:id/notifications` — 알림함 · 마감 주의 항목 확인
  - `/app/project/:id/reports` — 회의록·주간 보고·최종 보고서 생성 및 인쇄
  - `/app/project/:id/settings` — 프로젝트 멤버·가중치·개인 데이터 설정

**주소에 자기가 누구인지 적지 않습니다.** 로그인 화면으로 넘어가고, 그
뒤로는 서버가 세션 쿠키에서 신원을 읽습니다. 시연 계정은 `seed_demo.py` 가
찍어 줍니다 (비밀번호 `teamflow-demo`).

로비부터 여세요. 팀원마다 다른 브라우저(또는 시크릿 창)로 각자 로그인해
동의하면 녹음 버튼이 열립니다. 회의 중에는 **누구의 폰이 끊기고 있는지**가
여기 뜹니다 — 끝난 뒤에 알면 그 발언은 이미 사라진 뒤입니다.

**화면과 API 가 같은 오리진에서 나옵니다.** FastAPI 가 `frontend/public` 을
`/` 에 마운트하므로 터널 하나로 끝나고 CORS 설정이 필요 없습니다 — 폰에서
`getUserMedia()` 를 열려면 페이지와 API 를 둘 다 HTTPS 로 잡아야 하는데,
화면을 별도 서버에 두면 터널이 둘 필요합니다.

승인 화면의 후보 3건은 성격이 일부러 다릅니다 — 바로 승인 가능한 것,
담당자가 안 풀린 것, 확신도 0.34 짜리. **이 화면의 값어치는 "전부 승인"이
아니라 사람이 고쳐야 할 것을 골라내는 데** 있습니다.

> ⚠️ `ASR_BACKEND=fake` 는 오디오를 읽지 않고 대본을 돌려줍니다. 시연·개발
> 전용이며 `/health` 에 그대로 노출되므로 켜져 있으면 바로 보입니다.

> Docker에서 `llamacpp`·`vllm` 백엔드를 쓰면 해당 LLM 서버가 필요합니다.
> `transformers` 백엔드는 모델을 처리 프로세스에 적재하므로 별도 LLM 서버를 쓰지 않습니다.
> `app` 프로필에는 `beat` 도 들어 있습니다 — 이게 없으면 보존기간이 지난
> 원본 오디오가 **영영 삭제되지 않습니다** (법적 요구사항, docs/07 P5).
>
> GPU 가 있으면 `--profile gpu` 를 더합니다. 없어도 `app` 의 워커가 `gpu`
> 큐까지 읽으므로 전 구간이 돕니다 — 다만 ASR·화자분리는 CPU 로 돌아
> 느립니다.

**핵심 흐름이 전 구간 테스트로 검증됩니다.** `test_end_to_end.py` 는 **기기가 HTTP로 올린
청크가 칸반 업무가 될 때까지**를 한 번에 돌립니다. 모델을 모사하는 회귀 검사와
실제 FFmpeg·GPU 모델 검사(`scripts/verify_ai_pipeline.py`)를 구분합니다.
동의 게이트·청크 저장·무음 패딩·GCC-PHAT 정렬·주화자 판정·
환각 검증·승인 규칙은 전부 진짜입니다.

> 이 파일이 따로 있는 이유가 있습니다. 구간별 테스트가 전부 통과하는데도
> **아무도 회의 처리를 큐에 넣지 않았고, 잡은 항상 WAV 로더를 썼습니다.**
> 각 구간은 정상이었으니 구간별 테스트로는 원리적으로 못 잡습니다.

> 🔍 **구현하면서 설계 결함을 하나 잡았습니다.** 초기 산식은 병합 PR마다 고정 8점을 줬는데,
> 조작 저항성 테스트에서 **오타 PR 30개(250점)가 실제 기능 구현 1개(44점)를 이겼습니다.**
> 커밋 단위 조작 문제를 PR 단위로 옮겨놨을 뿐이었습니다.
> 고정 기본점 제거 + 사소변경 감쇠 + 카테고리 천장으로 수정했고, 200건까지 억제됩니다.
> 500건 이상은 물량이 이기지만 이건 원리적으로 못 막는 영역이라 **탐지해서 표시**합니다.
> 전말: [09번 문서 실험 4](docs/09-리스크와-검증-실험.md)

## 다음에 할 일

문서를 더 쓰는 것보다 **[실험](docs/09-리스크와-검증-실험.md)을 돌리는 게 낫습니다.**
결과에 따라 설계가 바뀌는 것들입니다.

| 순서 | 실험 | 소요 | 이걸로 결정되는 것 |
|---|---|---|---|
| 0 | 환경 구축 + VRAM 실측 | 2~5일 | 모델 배치 전략 (순차/상주/CPU 이관) |
| 1 | 한국어 ASR 비교 (Qwen3-ASR vs Whisper) | 3~4일 | ASR 모델 확정 + 발표 슬라이드 |
| 2 | **멀티트랙 vs 단일 마이크** | 1주 | 파이프라인 전체 구조 ⭐ |
| 3 | 소형 LLM + guided decoding 실용성 | 4~5일 | LLM 크기·모델 확정 |
| 4 | 조작 저항성 테스트 | 2~3일 | 기여도 산식 검증 + 발표 자료 |

병행해서 **[열린 질문 Q1·Q2·Q7](docs/archive/10-열린-질문.md)** 을 먼저 결정하세요.
백엔드 스택, 최종 목적지(→ LLM 라이선스), 팀 규모는 다른 모든 결정의 전제입니다.

---

## 원본 자료

이 연구는 두 개의 입력에서 출발했습니다.

1. **ChatGPT 대화** — 아이디어 발상 및 초기 기술 검토 ([전문](docs/원본자료/chatgpt-대화.md))
2. **TEAMFLOW AI 제안서** — 다른 팀원이 작성한 19장 구성 제안서 ([텍스트 추출본](docs/원본자료/제안서-TeamFlowAI.md))

둘 다 검증 대상이며, [00번](docs/archive/00-제안서-TeamFlowAI-검토.md)과
[01번](docs/archive/01-사실검증-2026-08.md) 문서가 그 결과입니다.

---

## 검증 한계

이 연구를 수행한 세션의 네트워크 정책이 `huggingface.co`, `arxiv.org`, `pyannote.ai`,
`gt-kim.github.io`, `chatgpt.com` 등에 대한 직접 페이지 열람을 차단했습니다.
내용은 웹 검색 결과를 교차 대조한 것이며, **직접 확인이 필요한 항목 14개**를
[09번 문서 §C](docs/09-리스크와-검증-실험.md)에 정리해 두었습니다.
