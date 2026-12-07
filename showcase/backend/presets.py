"""AI Showcase Studio 내장 체험 프리셋 (오디오 · 회의록 · Q&A · 채팅 시나리오)."""

from __future__ import annotations

from typing import Any

SHOWCASE_PRESETS: dict[str, dict[str, Any]] = {
    "sprint_meeting": {
        "id": "sprint_meeting",
        "category": "meeting",
        "title": "스프린트 주간 회의 (업무·결정·리스크 포함)",
        "utterances": [
            {
                "id": 1,
                "speaker": "김민수",
                "start_sec": 0.0,
                "end_sec": 4.8,
                "text": "이번 스프린트 인증 방식은 보안 때문에 HTTPOnly 세션 쿠키로 확정하기로 결정했습니다.",
            },
            {
                "id": 2,
                "speaker": "이하늘",
                "start_sec": 5.0,
                "end_sec": 9.5,
                "text": "좋아요, 동의합니다. 제가 이번 주 금요일까지 로그인 API 리팩토링과 회귀 테스트를 맡아서 구현하겠습니다.",
            },
            {
                "id": 3,
                "speaker": "박서연",
                "start_sec": 10.0,
                "end_sec": 14.5,
                "text": "우려되는 리스크가 하나 있는데, 모바일 Safari에서 오디오 녹음이 백그라운드로 내려가면 끊길 위험이 있습니다.",
            },
            {
                "id": 4,
                "speaker": "김민수",
                "start_sec": 15.0,
                "end_sec": 19.2,
                "text": "그 부분은 다음 회의에서 데스크톱 Electron 앱 우선 안내 정책으로 다시 논의하기로 하죠.",
            },
            {
                "id": 5,
                "speaker": "박서연",
                "start_sec": 19.5,
                "end_sec": 23.8,
                "text": "제가 내일까지 실시간 자막 UI 시안을 작성해서 공유하겠습니다.",
            },
        ],
    },
    "inefficient_meeting": {
        "id": "inefficient_meeting",
        "category": "inefficiency",
        "title": "비효율 패턴 체험 (반복·겹침·이탈·미응답 질문)",
        "utterances": [
            {
                "id": 1,
                "speaker": "김민수",
                "start_sec": 0.0,
                "end_sec": 5.0,
                "text": "로그인 API 응답 속도를 200ms 이하로 줄여야 한다는 점이 가장 중요합니다.",
            },
            {
                "id": 2,
                "speaker": "김민수",
                "start_sec": 4.5,
                "end_sec": 10.0,
                "text": "방금 말씀드렸듯이 로그인 API 응답 속도를 200ms 아래로 낮추는 게 최우선 과제입니다.",
            },
            {
                "id": 3,
                "speaker": "김민수",
                "start_sec": 9.4,
                "end_sec": 16.5,
                "text": "쿼리 인덱스도 잡아야 하고 커넥션 풀도 정리해야 하고 캐시 전략도 전면적으로 다시 손봐야 전체 지연시간을 안정적으로 방어할 수 있습니다.",
            },
            {
                "id": 4,
                "speaker": "이하늘",
                "start_sec": 17.0,
                "end_sec": 21.0,
                "text": "아 그런데 어제 먹은 점심 메뉴 파스타 가게가 정말 맛있더라고요.",
            },
            {
                "id": 5,
                "speaker": "박서연",
                "start_sec": 21.5,
                "end_sec": 25.0,
                "text": "혹시 이번 배포 일정은 금요일 오후 6시로 그대로 가는 건가요?",
            },
        ],
    },
    "multi_meeting_corpus": {
        "id": "multi_meeting_corpus",
        "category": "qa",
        "title": "다중 회의 근거 Q&A 샘플 코퍼스 (3개 회의)",
        "corpus": [
            {
                "utterance_id": 101,
                "meeting_id": 1,
                "meeting_title": "1주차 아키텍처 결정 회의",
                "speaker": "김민수",
                "start_sec": 12.0,
                "text": "외부 유료 API 비용을 0원으로 유지하기 위해 RTX 4090 로컬 GPU에서 Qwen3-ASR과 faster-whisper를 직접 구동하기로 확정했습니다.",
            },
            {
                "utterance_id": 102,
                "meeting_id": 1,
                "meeting_title": "1주차 아키텍처 결정 회의",
                "speaker": "이하늘",
                "start_sec": 45.0,
                "text": "기여도 화면에는 순위표와 단일 점수를 절대 넣지 않고, 구간과 신뢰도·근거 건수만 표시하기로 합의했습니다.",
            },
            {
                "utterance_id": 201,
                "meeting_id": 2,
                "meeting_title": "2주차 실시간 자막 설계 회의",
                "speaker": "박서연",
                "start_sec": 18.0,
                "text": "Zoom처럼 참여자별로 번역 언어를 따로 선택하고, 방에서 실제 구독된 언어만 1회 번역해 팬아웃하는 구조로 정했습니다.",
            },
            {
                "utterance_id": 202,
                "meeting_id": 2,
                "meeting_title": "2주차 실시간 자막 설계 회의",
                "speaker": "김민수",
                "start_sec": 55.0,
                "text": "실시간 자막은 개인정보 보호를 위해 기본적으로 메모리 스트림 전용으로만 흘려보내기로 결정했습니다.",
            },
            {
                "utterance_id": 301,
                "meeting_id": 3,
                "meeting_title": "3주차 배포 전환 회의",
                "speaker": "이하늘",
                "start_sec": 30.0,
                "text": "Vercel 서버리스 배포는 제거하고 Cloudflare Tunnel을 통해 로컬 RTX 4090 PC 서버로 단일화하기로 결정했습니다.",
            },
        ],
        "sample_questions": [
            "왜 외부 유료 API 대신 로컬 GPU를 쓰기로 했나요?",
            "실시간 자막 번역은 어떻게 최적화했나요?",
            "기여도 화면에 순위표를 안 넣는 원칙은 무엇인가요?",
        ],
    },
    "translation_samples": {
        "id": "translation_samples",
        "category": "translation",
        "title": "IT 팀 회의 번역 프리셋",
        "samples": [
            {
                "source_lang": "ko",
                "target_lang": "en",
                "text": "이번 주 금요일까지 팀플로우 실시간 자막 WebSocket 파이프라인과 칸반 연동을 마무리하겠습니다.",
                "glossary": {"팀플로우": "TeamFlow", "칸반": "Kanban"},
            },
            {
                "source_lang": "ko",
                "target_lang": "ja",
                "text": "회의에서 결정된 업무는 팀원의 최종 승인 후에만 칸반 보드에 등록됩니다.",
                "glossary": {"칸반 보드": "カンバンボード"},
            },
            {
                "source_lang": "en",
                "target_lang": "ko",
                "text": "We switched from serverless deployment to our local RTX 4090 server for sub-second live captions.",
                "glossary": {"RTX 4090": "RTX 4090"},
            },
        ],
    },
    "smart_assist_sample": {
        "id": "smart_assist_sample",
        "category": "assist",
        "title": "브리핑 · 채팅→업무 초안 프리셋",
        "brief_input": {
            "project_name": "TeamFlow AI v2",
            "overdue_tasks": [
                {"id": 12, "title": "실시간 자막 WebSocket 부하 테스트"},
                {"id": 15, "title": "모바일 390px 번역 언어 드롭다운 검증"},
            ],
            "unresolved_issues": [
                {"meeting_id": 4, "text": "기본 번역 엔진을 TranslateGemma와 Qwen2.5 중 무엇으로 둘지 최종 확정 필요"},
            ],
            "next_agenda": [
                {"meeting_id": 4, "text": "독립 AI Showcase Studio 시연 시나리오 리허설"},
                {"meeting_id": 4, "text": "Cloudflare Tunnel DNS 전환 점검"},
            ],
        },
        "chat_message": "@김민수 이번 주 금요일까지 실시간 자막 WebSocket 부하 테스트 마무리 부탁드려요",
        "existing_tasks": [
            {"id": 12, "title": "실시간 자막 WebSocket 부하 테스트", "status": "in_progress"},
            {"id": 18, "title": "회의록 마크다운 내보내기 포맷 정리", "status": "todo"},
        ],
        "member_names": ["김민수", "이하늘", "박서연"],
    },
}
