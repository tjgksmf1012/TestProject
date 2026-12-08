/** AI Showcase 한국어 라벨·숫자 포맷 공용 유틸리티 (COPY-007/008, SCFE-009). */

export const MODULE_LABEL: Record<string, string> = {
  stt_file: '파일 전사',
  live_caption: '실시간 자막',
  translate: 'AI 번역',
  translate_compare: '번역 비교',
  meeting_analysis: '회의 분석',
  utterance_types: '발언 분류',
  inefficiency: '비효율 탐지',
  semantic_qa: '근거 Q&A',
  pre_meeting_brief: '30초 브리핑',
  chat_to_task: '업무 초안',
};

export const ENGINE_LABEL: Record<string, string> = {
  realtime: '실시간',
  batch: '배치 분석',
  passthrough: '동일 언어 (번역 생략)',
  'korean-rules-v2': '규칙 분석',
  'rule-synthesis': '규칙 요약',
  'rule-only': '규칙 분석',
  'structured-rules': '규칙 분석',
  'input-guard': '입력 점검',
  'fact-grounded-synthesizer': '사실 기반 요약 엔진',
  semantic: '의미 분석',
  lexical: '키워드 분석',
  timestamp: '시간 분석',
  distribution: '분포 분석',
  discourse: '대화 흐름',
  rule: '규칙 분석',
  hybrid: '로컬 LLM + 규칙',
  fake: '테스트 엔진',
  'faster-whisper': 'faster-whisper',
  qwen3: 'Qwen3-ASR-1.7B',
  qwen: 'Qwen2.5-3B',
  translategemma: 'TranslateGemma-4B',
  nllb: 'NLLB-200',
  'bge-m3': 'bge-m3 의미 임베딩',
};

export const SEVERITY_LABEL: Record<string, string> = {
  high: '중요',
  medium: '보통',
  warn: '주의',
  warning: '주의',
  low: '낮음',
  info: '참고',
};

export const TIER_LABEL: Record<string, string> = {
  realtime: '실시간 처리',
  batch: '배치 처리',
  semantic: '의미 검색',
};

export const UTTERANCE_TYPE_LABEL: Record<string, string> = {
  question: '질문',
  answer: '정보 제공',
  proposal: '제안',
  agreement: '동의',
  objection: '반대 의견',
  refinement: '보완 의견',
  opinion: '의견',
  decision: '결정',
  request: '업무 요청',
  commitment: '일정 약속',
  confirmation: '확인 요청',
  social: '맞장구',
  other: '기타',
};

export const LANGUAGE_OPTIONS: ReadonlyArray<{ code: string; label: string }> = [
  { code: 'ko', label: '한국어' },
  { code: 'en', label: 'English' },
  { code: 'ja', label: '日本語' },
  { code: 'zh', label: '中文' },
  { code: 'es', label: 'Español' },
  { code: 'fr', label: 'Français' },
  { code: 'de', label: 'Deutsch' },
  { code: 'vi', label: 'Tiếng Việt' },
];

export function labelModule(code: string): string {
  return MODULE_LABEL[code] ?? code;
}

export function labelEngine(name: string): string {
  if (!name) return '-';
  const direct = ENGINE_LABEL[name];
  if (direct) return direct;
  if (name.includes(' + ')) {
    return name
      .split(' + ')
      .map((part) => labelEngine(part.trim()))
      .join(' + ');
  }
  if (name.includes('bge-m3')) return 'bge-m3 의미 검색';
  if (name.includes('Qwen2.5-3B')) return 'Qwen2.5-3B';
  if (name.includes('nllb-200')) return 'NLLB-200';
  if (name.includes('korean-rules')) return '규칙 분석';
  return name;
}

export function labelSeverity(sev: string): string {
  return SEVERITY_LABEL[sev.toLowerCase()] ?? sev;
}

export function labelTier(tier: string): string {
  return TIER_LABEL[tier.toLowerCase()] ?? tier;
}

export function fmtNum(n: number | null | undefined): string {
  if (n === null || n === undefined || !Number.isFinite(n)) return '-';
  return n.toLocaleString('ko-KR');
}

export function fmtLatency(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return '-';
  if (ms < 1) return '< 0.01초';
  if (ms >= 1000) return `${(ms / 1000).toFixed(1)}초`;
  if (ms >= 100) return `${(ms / 1000).toFixed(2)}초`;
  return `${Math.round(ms)}ms`;
}

export function fmtRtfSpeed(rtf: number | null | undefined): string {
  if (rtf === null || rtf === undefined || !Number.isFinite(rtf) || rtf <= 0) return '';
  const speed = 1 / Math.max(0.01, rtf);
  if (speed >= 1.5) {
    return `실시간 대비 ${Math.round(speed)}배 빠름 (RTF ${rtf.toFixed(2)})`;
  }
  return `RTF ${rtf.toFixed(2)}`;
}

export function fmtLatencyTransparent(
  ms: number | null | undefined,
  opts?: { cached?: boolean; kind?: 'rule' | 'embedding' | 'search' | 'gpu' },
): string {
  if (opts?.cached) {
    return '캐시 즉시 응답 (< 0.01초)';
  }
  if (opts?.kind === 'rule' && (ms ?? 0) < 5) {
    return '규칙 즉시 정리 (< 0.01초)';
  }
  if (opts?.kind === 'search' || opts?.kind === 'embedding') {
    return `실시간 의미 검색 (${fmtLatency(ms)})`;
  }
  if (ms !== null && ms !== undefined && ms < 1) {
    return '실시간 즉시 처리 (< 0.01초)';
  }
  return fmtLatency(ms);
}
