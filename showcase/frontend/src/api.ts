export interface PrewarmStatus {
  state: 'disabled' | 'warming' | 'ready' | 'error' | string;
  ready: string[];
  total: number;
  error: string | null;
}

export interface ShowcaseConfig {
  kiosk_default: boolean;
  idle_timeout_sec: number;
  idle_countdown_sec: number;
  allow_gpu_unload: boolean;
  teamflow_app_url: string;
}

export interface SampleAudioItem {
  filename: string;
  title: string;
  description: string;
  speakers: number;
  duration_hint: string;
  language?: string;
  audio_url: string;
  download_url: string;
}

export interface SynthMeetingResult {
  audio_id: string;
  filename: string;
  duration_sec: number;
  speaker_count: number;
  size_bytes: number;
  audio_url: string;
  download_url: string;
}

export interface GpuStatus {
  gpu: {
    available: boolean;
    device_name: string;
    cuda_version: string | null;
    vram_total_mb: number;
    vram_used_mb: number;
    vram_free_mb: number;
    utilization_pct: number | null;
    temperature_c: number | null;
    driver_version: string | null;
  };
  vram_soft_limit_mb: number;
  loaded_models: Array<{
    slot: string;
    model_name: string;
    tier: string;
    estimated_vram_mb: number;
    idle_sec: number;
  }>;
  prewarm?: PrewarmStatus;
  via_hub?: boolean;
  hub_status?: 'connected' | 'busy' | 'offline' | 'inprocess' | string;
}

export interface RunSummary {
  id: string;
  module_type: string;
  model_name: string;
  preview?: string | null;
  latency_ms: number;
  rtf: number | null;
  cached?: boolean;
  created_at: string | null;
}

export interface RunDetailBundle {
  run: {
    id: string;
    module_type: string;
    model_name: string;
    latency_ms: number;
    rtf: number | null;
    created_at: string | null;
  };
  segments: Array<{
    seq: number;
    speaker: string;
    start_sec: number;
    end_sec: number;
    text: string;
    confidence: number;
  }>;
  translations: Array<{
    engine: string;
    source_lang: string;
    target_lang: string;
    source_text: string;
    translated_text: string;
    latency_ms: number;
  }>;
  artifacts: Array<{
    type: string;
    result: Record<string, unknown>;
  }>;
}

interface ValidationErrorItem {
  loc?: Array<string | number>;
  msg?: string;
}

function formatErrorDetail(detail: unknown, status: number): string {
  if (typeof detail === 'string' && detail.trim()) {
    return detail.trim();
  }
  // SCFE-001 (P0): FastAPI 422 배열 detail 이 [object Object] 로 노출되지 않도록 포맷
  if (Array.isArray(detail) && detail.length > 0) {
    const parts = (detail as ValidationErrorItem[])
      .slice(0, 3)
      .map((item) => {
        if (!item || typeof item !== 'object') return String(item);
        const field = Array.isArray(item.loc)
          ? item.loc.filter((seg) => seg !== 'body').join('.')
          : '';
        const rawMsg = typeof item.msg === 'string' ? item.msg : '유효하지 않은 값';
        // P2-01: FastAPI/Pydantic 영문 리스트·문자열 길이 오류를 친절한 한국어로 변환
        const maxListMatch = rawMsg.match(/at most (\d+) items.*not (\d+)/i);
        if (maxListMatch) {
          return `최대 ${maxListMatch[1]}줄까지만 입력할 수 있습니다 (현재 ${maxListMatch[2]}줄)`;
        }
        const minListMatch = rawMsg.match(/at least (\d+) item/i);
        if (minListMatch) {
          return `최소 ${minListMatch[1]}줄 이상 입력해 주세요`;
        }
        if (/at least 1 character/i.test(rawMsg)) {
          return '빈 내용은 입력할 수 없습니다';
        }
        return field ? `${field}: ${rawMsg}` : rawMsg;
      })
      .filter(Boolean);
    if (parts.length > 0) {
      return `입력값을 확인해 주세요 (${parts.join(' · ')})`;
    }
  }
  if (detail && typeof detail === 'object') {
    const msg = (detail as { message?: unknown }).message;
    if (typeof msg === 'string' && msg.trim()) return msg.trim();
  }
  if (status === 413) return '업로드 파일 크기가 100MB 상한을 초과했습니다.';
  if (status === 503 || status === 504) {
    return '로컬 AI 허브가 응답하지 않거나 추론이 지연되고 있습니다. 잠시 후 다시 시도해 주세요.';
  }
  return `요청에 실패했습니다 (HTTP ${status})`;
}

export function isAbortError(err: unknown): boolean {
  return err instanceof DOMException && err.name === 'AbortError';
}

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(url, init);
  } catch (err) {
    if (isAbortError(err)) throw err;
    throw new Error('서버에 연결할 수 없습니다. 로컬 Showcase 서버 상태를 확인해 주세요.');
  }
  if (!res.ok) {
    let msg = formatErrorDetail(null, res.status);
    try {
      const data = (await res.json()) as { detail?: unknown };
      msg = formatErrorDetail(data?.detail, res.status);
    } catch {
      /* ignore non-JSON body */
    }
    throw new Error(msg);
  }
  return (await res.json()) as T;
}

export const showcaseApi = {
  config: (signal?: AbortSignal) => req<ShowcaseConfig>('/api/showcase/config', { signal }),
  resetSession: (signal?: AbortSignal) =>
    req<{ ok: boolean; session_reset: boolean }>('/api/showcase/session/reset', {
      method: 'POST',
      signal,
    }),
  sampleAudioUrl: (filename: string) =>
    `/api/showcase/samples/${encodeURIComponent(filename)}`,
  sampleAudioDownloadUrl: (filename: string) =>
    `/api/showcase/samples/${encodeURIComponent(filename)}?download=1`,
  synthMeeting: (
    payload: {
      utterances: Array<{ speaker: string; text: string }>;
      filename_hint?: string;
    },
    signal?: AbortSignal,
  ) =>
    req<SynthMeetingResult>('/api/showcase/tts/meeting', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal,
    }),
  gpuStatus: (signal?: AbortSignal) => req<GpuStatus>('/api/showcase/gpu/status', { signal }),
  gpuUnload: (slot: string | null = null, signal?: AbortSignal) =>
    req<GpuStatus>('/api/showcase/gpu/unload', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ slot }),
      signal,
    }),
  presets: (signal?: AbortSignal) =>
    req<{
      presets: Record<string, any>;
      sample_audio_files: string[];
      sample_audio_catalog?: SampleAudioItem[];
      supported_languages: Record<string, { name: string; en_name: string }>;
      default_live_asr_model: string;
    }>('/api/showcase/presets', { signal }),
  runs: (signal?: AbortSignal) =>
    req<{ runs: RunSummary[] }>('/api/showcase/runs?limit=25', { signal }),
  runDetail: (runId: string, signal?: AbortSignal) =>
    req<RunDetailBundle>(`/api/showcase/runs/${encodeURIComponent(runId)}`, { signal }),
  sttFile: (form: FormData, signal?: AbortSignal) =>
    req<{
      run_id: string;
      filename: string;
      engine: string;
      language: string;
      duration_sec: number;
      latency_ms: number;
      rtf: number;
      diarization_used: boolean;
      diarization_note?: string | null;
      speakers: string[];
      segments: Array<{
        seq: number;
        speaker: string;
        start_sec: number;
        end_sec: number;
        text: string;
        confidence: number;
      }>;
    }>('/api/showcase/stt/file', { method: 'POST', body: form, signal }),
  translate: (payload: Record<string, unknown>, signal?: AbortSignal) =>
    req<{
      run_id: string;
      translated_text: string;
      effective_engine: string;
      latency_ms: number;
      cached: boolean;
      fallback_note?: string | null;
    }>('/api/showcase/translate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal,
    }),
  translateCompare: (payload: Record<string, unknown>, signal?: AbortSignal) =>
    req<{
      run_id?: string;
      results: Array<{
        requested_engine: string;
        effective_engine: string;
        translated_text: string;
        latency_ms: number;
        cached?: boolean;
        fallback_note?: string | null;
      }>;
    }>('/api/showcase/translate/compare', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal,
    }),
  analyzeMeeting: (payload: Record<string, unknown>, signal?: AbortSignal) =>
    req<{
      run_id: string;
      engine: string;
      latency_ms: number;
      summary: string;
      decisions: string[];
      tasks: Array<{
        title: string;
        assignee_hint: string | null;
        due_date_hint: string | null;
        evidence_ids: number[];
      }>;
      unresolved_issues: string[];
      next_agenda: string[];
      highlights: Array<{
        utterance_id: number;
        speaker: string;
        reason: string;
        text: string;
      }>;
    }>('/api/showcase/analyze/meeting', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal,
    }),
  classifyUtterances: (payload: Record<string, unknown>, signal?: AbortSignal) =>
    req<{
      run_id: string;
      engine: string;
      latency_ms: number;
      distribution: Record<string, number>;
      items: Array<{
        index: number;
        speaker: string;
        text: string;
        label: string;
        label_ko: string;
        confidence: number;
        rule_label: string;
      }>;
    }>('/api/showcase/analyze/utterance-types', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal,
    }),
  analyzeInefficiency: (payload: Record<string, unknown>, signal?: AbortSignal) =>
    req<{
      run_id: string;
      engine: string;
      latency_ms: number;
      signal_count: number;
      signals: Array<{
        kind: string;
        kind_ko: string;
        severity: string;
        score: number;
        method: string;
        utterance_ids?: number[];
        detail: string;
      }>;
    }>('/api/showcase/analyze/inefficiency', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal,
    }),
  semanticQa: (payload: Record<string, unknown>, signal?: AbortSignal) =>
    req<{
      run_id: string;
      grounded: boolean;
      answer: string;
      embedding_engine: string;
      llm_engine: string;
      latency_ms: number;
      citations: Array<{
        utterance_id: number;
        meeting_title: string;
        speaker: string;
        text: string;
        similarity: number;
      }>;
    }>('/api/showcase/search/ask', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal,
    }),
  preMeetingBrief: (payload: Record<string, unknown>, signal?: AbortSignal) =>
    req<{
      run_id?: string;
      headline: string;
      engine: string;
      latency_ms: number;
      bullets: Array<{ category: string; label: string; detail: string }>;
    }>('/api/showcase/brief/pre-meeting', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal,
    }),
  chatToTaskDraft: (payload: Record<string, unknown>, signal?: AbortSignal) =>
    req<{
      run_id?: string;
      suggested_title: string;
      suggested_due_date: string | null;
      suggested_assignee_hint: string | null;
      has_duplicate_warning: boolean;
      is_likely_task?: boolean;
      non_task_note?: string | null;
      similar_existing_tasks: Array<{ task_id: number | null; title: string; similarity: number }>;
      latency_ms: number;
    }>('/api/showcase/draft/chat-to-task', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal,
    }),
};
