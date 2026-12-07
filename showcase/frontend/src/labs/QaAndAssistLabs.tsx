import { useState } from 'react';
import { showcaseApi, type GpuStatus, type RunSummary } from '../api.ts';

export function SemanticQaLab({
  corpus,
  sampleQuestions,
  onRunComplete,
}: {
  corpus: Array<Record<string, unknown>>;
  sampleQuestions: string[];
  onRunComplete: () => void;
}) {
  const [question, setQuestion] = useState(
    sampleQuestions[0] ?? '왜 외부 유료 API 대신 로컬 GPU를 쓰기로 했나요?',
  );
  const [busy, setBusy] = useState(false);
  const [res, setRes] = useState<Awaited<ReturnType<typeof showcaseApi.semanticQa>> | null>(null);
  const [error, setError] = useState<string | null>(null);

  const ask = async (q?: string) => {
    const query = (q ?? question).trim();
    if (!query) return;
    setQuestion(query);
    setBusy(true);
    setError(null);
    try {
      setRes(await showcaseApi.semanticQa({ question: query, corpus, top_k: 4, use_llm: true }));
      onRunComplete();
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Q&A 실패');
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <div className="stage__head">
        <div>
          <h1 className="stage__title">크로스-미팅 시맨틱 Q&A</h1>
          <p className="stage__sub">bge-m3 벡터 검색 + 발화 ID 근거 제한 답변 (근거 없으면 솔직히 미답변)</p>
        </div>
      </div>

      <div className="card">
        <div className="row">
          {sampleQuestions.map((sq, i) => (
            <button key={i} type="button" className="btn btn--sm" onClick={() => void ask(sq)}>
              {sq}
            </button>
          ))}
        </div>
        <div className="row">
          <input
            type="text"
            className="input"
            style={{ flex: 1 }}
            value={question}
            onChange={(e) => setQuestion(e.target.value)}
            placeholder="과거 회의록에 자연어로 질문해 보세요"
          />
          <button
            type="button"
            className="btn btn--primary"
            disabled={busy || !question.trim()}
            onClick={() => void ask()}
          >
            {busy ? '탐색 중…' : '근거 질문'}
          </button>
        </div>
        {error && <div className="err-box">{error}</div>}
      </div>

      {res && (
        <div className="card">
          <div className="row">
            <span className={`badge ${res.grounded ? 'badge--ok' : 'badge--warn'}`}>
              {res.grounded ? '근거 확인됨' : '근거 없음'}
            </span>
            <span className="badge badge--accent">{res.embedding_engine}</span>
            <span className="badge mono">{res.latency_ms}ms</span>
          </div>
          <p style={{ margin: 0, fontSize: 16, lineHeight: 1.65 }}>{res.answer}</p>
          <div className="seg-list">
            {res.citations.map((c) => (
              <div key={c.utterance_id} className="seg-row">
                <div className="seg-row__head">
                  <span>
                    <strong>{c.speaker}</strong> · {c.meeting_title}
                  </span>
                  <span className="badge badge--accent mono">
                    #{c.utterance_id} · {Math.round(c.similarity * 100)}%
                  </span>
                </div>
                <p className="seg-row__text">“{c.text}”</p>
              </div>
            ))}
          </div>
        </div>
      )}
    </>
  );
}

export function SmartAssistLab({
  preset,
  onRunComplete,
}: {
  preset: any;
  onRunComplete: () => void;
}) {
  const [chatText, setChatText] = useState<string>(
    preset?.chat_message ?? '@김민수 이번 주 금요일까지 실시간 자막 테스트 마무리 부탁드려요',
  );
  const [briefRes, setBriefRes] = useState<
    Awaited<ReturnType<typeof showcaseApi.preMeetingBrief>> | null
  >(null);
  const [draftRes, setDraftRes] = useState<
    Awaited<ReturnType<typeof showcaseApi.chatToTaskDraft>> | null
  >(null);
  const [busy, setBusy] = useState(false);

  const runBrief = async () => {
    setBusy(true);
    try {
      setBriefRes(await showcaseApi.preMeetingBrief(preset?.brief_input ?? { project_name: 'TeamFlow' }));
      onRunComplete();
    } finally {
      setBusy(false);
    }
  };

  const runDraft = async () => {
    setBusy(true);
    try {
      setDraftRes(
        await showcaseApi.chatToTaskDraft({
          message_text: chatText,
          existing_tasks: preset?.existing_tasks ?? [],
          member_names: preset?.member_names ?? ['김민수', '이하늘', '박서연'],
        }),
      );
      onRunComplete();
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <div className="stage__head">
        <div>
          <h1 className="stage__title">회의 전 30초 브리핑 · 채팅→업무 초안</h1>
          <p className="stage__sub">미해결·지연 업무 자동 요약 및 채팅 업무 변환 시 시맨틱 중복 경고</p>
        </div>
      </div>

      <div className="grid-2">
        <div className="card">
          <div className="row" style={{ justifyContent: 'space-between' }}>
            <strong>회의 전 30초 브리핑</strong>
            <button type="button" className="btn btn--primary btn--sm" disabled={busy} onClick={() => void runBrief()}>
              브리핑 생성
            </button>
          </div>
          {briefRes ? (
            <>
              <div className="row">
                <span className="badge badge--accent">{briefRes.headline}</span>
                <span className="badge mono">{briefRes.latency_ms}ms</span>
              </div>
              <div className="seg-list">
                {briefRes.bullets.map((b, i) => (
                  <div key={i} className="seg-row">
                    <strong>{b.label}</strong>
                    <span className="muted" style={{ fontSize: 13 }}>
                      {b.detail}
                    </span>
                  </div>
                ))}
              </div>
            </>
          ) : (
            <span className="muted" style={{ fontSize: 13 }}>
              버튼을 눌러 이전 회의 미해결·기한 경과 업무 3줄 브리핑을 생성해 보세요.
            </span>
          )}
        </div>

        <div className="card">
          <div className="row" style={{ justifyContent: 'space-between' }}>
            <strong>채팅 → 업무 초안 & 중복 감지</strong>
            <button type="button" className="btn btn--primary btn--sm" disabled={busy} onClick={() => void runDraft()}>
              초안 추출
            </button>
          </div>
          <textarea
            className="textarea"
            style={{ minHeight: 84 }}
            value={chatText}
            onChange={(e) => setChatText(e.target.value)}
          />
          {draftRes && (
            <div className="seg-row">
              <strong>제목 제안: {draftRes.suggested_title}</strong>
              <div className="row">
                {draftRes.suggested_assignee_hint && (
                  <span className="badge">담당 힌트: {draftRes.suggested_assignee_hint}</span>
                )}
                {draftRes.suggested_due_date && (
                  <span className="badge badge--accent">마감 파싱: {draftRes.suggested_due_date}</span>
                )}
              </div>
              {draftRes.has_duplicate_warning && (
                <div className="row" style={{ marginTop: 6 }}>
                  <span className="badge badge--warn">
                    유사 기존 업무 발견:{' '}
                    {draftRes.similar_existing_tasks
                      .map((t) => `${t.title} (${Math.round(t.similarity * 100)}%)`)
                      .join(', ')}
                  </span>
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </>
  );
}

export function GpuMonitorLab({
  gpu,
  runs,
  onUnload,
}: {
  gpu: GpuStatus | null;
  runs: RunSummary[];
  onUnload: (slot: string | null) => void;
}) {
  const pct =
    gpu && gpu.gpu.vram_total_mb > 0
      ? Math.round((gpu.gpu.vram_used_mb / gpu.gpu.vram_total_mb) * 100)
      : 0;
  return (
    <>
      <div className="stage__head">
        <div>
          <h1 className="stage__title">RTX 4090 GPU · 벤치마크 모니터</h1>
          <p className="stage__sub">공유 로컬 AI 허브 실시간 VRAM 상태 및 실행 지연 이력</p>
        </div>
        <button type="button" className="btn" onClick={() => onUnload(null)}>
          적재 모델 전체 언로드
        </button>
      </div>

      <div className="grid-2">
        <div className="card">
          <strong>하드웨어 상태</strong>
          <div className="stat-grid">
            <div className="stat">
              <span className="stat__k">GPU</span>
              <span className="stat__v">{gpu?.gpu.device_name ?? '확인 중'}</span>
            </div>
            <div className="stat">
              <span className="stat__k">VRAM</span>
              <span className="stat__v">
                {gpu ? `${gpu.gpu.vram_used_mb} / ${gpu.gpu.vram_total_mb} MB` : '-'}
              </span>
            </div>
            <div className="stat">
              <span className="stat__k">온도</span>
              <span className="stat__v">
                {gpu?.gpu.temperature_c != null ? `${gpu.gpu.temperature_c}°C` : '-'}
              </span>
            </div>
            <div className="stat">
              <span className="stat__k">사용률</span>
              <span className="stat__v">
                {gpu?.gpu.utilization_pct != null ? `${gpu.gpu.utilization_pct}%` : '-'}
              </span>
            </div>
          </div>
          <div className="gpu-bar">
            <div className="gpu-bar__fill" style={{ width: `${pct}%` }} />
          </div>
        </div>

        <div className="card">
          <strong>현재 VRAM 적재 모델 ({gpu?.loaded_models.length ?? 0})</strong>
          <div className="seg-list">
            {(gpu?.loaded_models ?? []).length === 0 ? (
              <span className="muted" style={{ fontSize: 13 }}>
                아직 적재된 모델이 없습니다. AI 모듈을 실행하면 자동으로 로드됩니다.
              </span>
            ) : (
              gpu!.loaded_models.map((m) => (
                <div key={m.slot} className="seg-row">
                  <div className="seg-row__head">
                    <strong>{m.model_name}</strong>
                    <button type="button" className="btn btn--sm" onClick={() => onUnload(m.slot)}>
                      해제
                    </button>
                  </div>
                  <span className="mono muted" style={{ fontSize: 12 }}>
                    {m.tier} · ~{m.estimated_vram_mb}MB · 유휴 {m.idle_sec}s
                  </span>
                </div>
              ))
            )}
          </div>
        </div>
      </div>

      <div className="card">
        <strong>최근 실행 벤치마크 이력 ({runs.length}건)</strong>
        <div className="seg-list">
          {runs.map((r) => (
            <div key={r.id} className="seg-row">
              <div className="seg-row__head">
                <div className="row">
                  <span className="badge badge--accent">{r.module_type}</span>
                  <span className="mono" style={{ fontSize: 12 }}>
                    {r.model_name}
                  </span>
                </div>
                <span className="badge badge--ok mono">
                  {r.latency_ms}ms{r.rtf != null ? ` · RTF ${r.rtf}` : ''}
                </span>
              </div>
            </div>
          ))}
        </div>
      </div>
    </>
  );
}
