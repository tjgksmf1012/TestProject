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
                "end_sec": 5.2,
                "text": "로그인 API 응답 속도를 200ms 이하로 줄여야 한다는 점이 가장 중요합니다.",
            },
            {
                "id": 2,
                "speaker": "이하늘",
                "start_sec": 4.4,
                "end_sec": 7.4,
                "text": "맞아요, 로그인 API 응답 속도를 200ms 아래로 낮추는 게 최우선 과제입니다.",
            },
            {
                "id": 3,
                "speaker": "김민수",
                "start_sec": 6.5,
                "end_sec": 18.0,
                "text": (
                    "쿼리 인덱스도 잡아야 하고 커넥션 풀도 정리해야 하며 캐시 전략과 "
                    "지연시간 모니터링, 장애 복구 시나리오, 부하 테스트 기준, 서버 배포 전 점검 목록까지 "
                    "오늘 회의에서 한 번에 정리해야 전체 응답 속도를 안정적으로 방어할 수 있습니다."
                ),
            },
            {
                "id": 4,
                "speaker": "이하늘",
                "start_sec": 18.5,
                "end_sec": 22.0,
                "text": "아 그런데 어제 먹은 점심 메뉴 파스타 가게가 정말 맛있더라고요.",
            },
            {
                "id": 5,
                "speaker": "박서연",
                "start_sec": 22.5,
                "end_sec": 26.0,
                "text": "혹시 이번 배포 일정은 금요일 오후 6시가 맞나요?",
            },
        ],
    },
    "exhibition_meeting": {
        "id": "exhibition_meeting",
        "category": "exhibition",
        "title": "전시회 팀 발표 준비 회의 (누구나 공감하는 일상 대화)",
        "utterances": [
            {
                "id": 1,
                "speaker": "김민수",
                "start_sec": 0.0,
                "end_sec": 5.5,
                "text": "이번 전시회 부스 발표 순서는 체험 시연을 먼저 보여주고 마지막에 질의응답을 받기로 결정했습니다.",
            },
            {
                "id": 2,
                "speaker": "이하늘",
                "start_sec": 6.0,
                "end_sec": 12.0,
                "text": "네, 동의합니다. 제가 이번 주 금요일까지 발표 자료와 홍보 포스터 초안을 맡아서 정리하겠습니다.",
            },
            {
                "id": 3,
                "speaker": "박서연",
                "start_sec": 12.5,
                "end_sec": 18.0,
                "text": "좋습니다. 그럼 저는 내일까지 체험 부스 안내 문구와 진행 일정을 작성해서 공유하겠습니다.",
            },
        ],
    },
    "exhibition_inefficient": {
        "id": "exhibition_inefficient",
        "category": "exhibition",
        "title": "비효율 회의 진단 체험 (반복·말 겹침·삼천포·답변 없는 질문)",
        "utterances": [
            {
                "id": 1,
                "speaker": "김민수",
                "start_sec": 0.0,
                "end_sec": 5.2,
                "text": "이번 전시 발표는 처음 3분 안에 체험 화면부터 보여 주는 게 가장 중요합니다.",
            },
            {
                "id": 2,
                "speaker": "이하늘",
                "start_sec": 4.4,
                "end_sec": 7.4,
                "text": "맞아요, 이번 전시 발표는 처음 3분 안에 체험 화면부터 보여 주는 게 가장 중요합니다.",
            },
            {
                "id": 3,
                "speaker": "김민수",
                "start_sec": 6.5,
                "end_sec": 19.5,
                "text": (
                    "그래서 발표 자료 첫 화면 구성부터 다시 잡고, 전시 부스 안내 포스터 문구도 "
                    "누구나 쉽게 읽을 수 있게 고쳐야 하며, 관람객 질문 대비표와 리허설 시간표, "
                    "마이크 점검 목록, 현장 교대 근무표, 예비 케이블 준비, 안내 배너 설치 위치, "
                    "체험 순서 안내판까지 오늘 회의에서 한 번에 방향을 다 정해 두어야 "
                    "행사 당일 현장에서 당황하지 않고 안정적으로 진행할 수 있습니다."
                ),
            },
            {
                "id": 4,
                "speaker": "이하늘",
                "start_sec": 20.0,
                "end_sec": 23.5,
                "text": "아 그런데 어제 먹은 점심 파스타 가게가 정말 맛있더라고요.",
            },
            {
                "id": 5,
                "speaker": "박서연",
                "start_sec": 24.0,
                "end_sec": 27.5,
                "text": "혹시 다음 주 화요일 리허설 장소는 몇 시부터 빌려 둔 건가요?",
            },
        ],
    },
    "exhibition_qa_corpus": {
        "id": "exhibition_qa_corpus",
        "category": "exhibition",
        "title": "전시 체험관 지난 회의록 (일상 한국어)",
        "corpus": [
            {
                "utterance_id": 101,
                "meeting_id": 1,
                "meeting_title": "1주차 프로젝트 방향 회의",
                "speaker": "김민수",
                "start_sec": 12.0,
                "text": "외부 유료 서버 비용을 0원으로 유지하고 목소리 유출을 막기 위해, 지금 이 컴퓨터의 그래픽카드 안에서 AI를 직접 돌리기로 확정했습니다.",
            },
            {
                "utterance_id": 102,
                "meeting_id": 1,
                "meeting_title": "1주차 프로젝트 방향 회의",
                "speaker": "이하늘",
                "start_sec": 45.0,
                "text": "팀원 기여도 화면에는 순위표와 개인 점수를 절대 넣지 않고, 실제 활동 근거 건수와 팀 합의로만 기록하기로 정했습니다.",
            },
            {
                "utterance_id": 201,
                "meeting_id": 2,
                "meeting_title": "2주차 전시 부스 준비 회의",
                "speaker": "박서연",
                "start_sec": 18.0,
                "text": "관람객마다 원하는 언어(영어·일본어·중국어·스페인어)를 골라 실시간 자막과 번역을 바로 볼 수 있게 만들기로 정했습니다.",
            },
            {
                "utterance_id": 202,
                "meeting_id": 2,
                "meeting_title": "2주차 전시 부스 준비 회의",
                "speaker": "김민수",
                "start_sec": 55.0,
                "text": "실시간 자막은 개인정보 보호를 위해 서버에 녹음 파일을 남기지 않고 화면에 바로 흘려보내기로 결정했습니다.",
            },
            {
                "utterance_id": 301,
                "meeting_id": 3,
                "meeting_title": "3주차 발표 일정 확정 회의",
                "speaker": "이하늘",
                "start_sec": 30.0,
                "text": "다음 주 금요일 오전 10시까지 전시 부스 안내 포스터와 체험 영상을 완성하고 목요일 오후 2시에 최종 리허설을 진행하기로 했습니다.",
            },
        ],
        "sample_questions": [
            "왜 외부 유료 서버 대신 이 컴퓨터에서 AI를 돌리기로 했나요?",
            "기여도 화면에 순위표를 안 넣는 원칙은 무엇인가요?",
            "전시 부스 안내 포스터와 리허설 일정은 언제인가요?",
        ],
    },
    "exhibition_assist": {
        "id": "exhibition_assist",
        "category": "exhibition",
        "title": "전시 체험관 팀 비서 샘플 (일상 업무)",
        "brief_input": {
            "project_name": "전시회 준비팀",
            "overdue_tasks": [
                {"id": 12, "title": "전시 발표 자료 최종 점검 및 리허설"},
                {"id": 15, "title": "부스 방문객 안내문 오탈자 확인"},
            ],
            "unresolved_issues": [
                {"meeting_id": 4, "text": "체험 부스 대기 안내 문구를 더 짧고 쉽게 다듬을지 최종 결정 필요"},
            ],
            "next_agenda": [
                {"meeting_id": 4, "text": "목요일 오후 2시 발표 최종 리허설 진행"},
                {"meeting_id": 4, "text": "팀원별 부스 교대 근무 시간표 확정"},
            ],
        },
        "chat_message": "@김민수 이번 주 금요일까지 전시 발표 자료 최종 점검 부탁드려요",
        "existing_tasks": [
            {"id": 12, "title": "전시 발표 자료 최종 점검 및 리허설", "status": "in_progress"},
            {"id": 18, "title": "부스 안내 포스터 인쇄 발주", "status": "todo"},
        ],
        "member_names": ["김민수", "이하늘", "박서연"],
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
