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
  via_hub?: boolean;
}

export interface RunSummary {
  id: string;
  module_type: string;
  model_name: string;
  latency_ms: number;
  rtf: number | null;
  created_at: string | null;
}

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  if (!res.ok) {
    let msg = `요청 실패 (${res.status})`;
    try {
      const data = (await res.json()) as { detail?: string };
      if (data.detail) msg = data.detail;
    } catch {
      /* ignore */
    }
    throw new Error(msg);
  }
  return (await res.json()) as T;
}

export const showcaseApi = {
  gpuStatus: () => req<GpuStatus>('/api/showcase/gpu/status'),
  gpuUnload: (slot: string | null = null) =>
    req<GpuStatus>('/api/showcase/gpu/unload', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ slot }),
    }),
  presets: () =>
    req<{
      presets: Record<string, any>;
      sample_audio_files: string[];
      supported_languages: Record<string, { name: string; en_name: string }>;
      default_live_asr_model: string;
    }>('/api/showcase/presets'),
  runs: () => req<{ runs: RunSummary[] }>('/api/showcase/runs?limit=20'),
  sttFile: (form: FormData) =>
    req<{
      run_id: string;
      filename: string;
      engine: string;
      language: string;
      duration_sec: number;
      latency_ms: number;
      rtf: number;
      diarization_used: boolean;
      speakers: string[];
      segments: Array<{
        seq: number;
        speaker: string;
        start_sec: number;
        end_sec: number;
        text: string;
        confidence: number;
      }>;
    }>('/api/showcase/stt/file', { method: 'POST', body: form }),
  translate: (payload: Record<string, unknown>) =>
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
    }),
  translateCompare: (payload: Record<string, unknown>) =>
    req<{
      results: Array<{
        requested_engine: string;
        effective_engine: string;
        translated_text: string;
        latency_ms: number;
        fallback_note?: string | null;
      }>;
    }>('/api/showcase/translate/compare', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  analyzeMeeting: (payload: Record<string, unknown>) =>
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
    }),
  classifyUtterances: (payload: Record<string, unknown>) =>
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
    }),
  analyzeInefficiency: (payload: Record<string, unknown>) =>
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
        detail: string;
      }>;
    }>('/api/showcase/analyze/inefficiency', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  semanticQa: (payload: Record<string, unknown>) =>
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
    }),
  preMeetingBrief: (payload: Record<string, unknown>) =>
    req<{
      headline: string;
      engine: string;
      latency_ms: number;
      bullets: Array<{ category: string; label: string; detail: string }>;
    }>('/api/showcase/brief/pre-meeting', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  chatToTaskDraft: (payload: Record<string, unknown>) =>
    req<{
      suggested_title: string;
      suggested_due_date: string | null;
      suggested_assignee_hint: string | null;
      has_duplicate_warning: boolean;
      similar_existing_tasks: Array<{ task_id: number | null; title: string; similarity: number }>;
      latency_ms: number;
    }>('/api/showcase/draft/chat-to-task', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
};
