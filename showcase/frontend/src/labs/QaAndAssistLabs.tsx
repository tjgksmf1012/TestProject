import { useEffect, useRef, useState } from 'react';
import { isAbortError, showcaseApi, type GpuStatus, type RunSummary } from '../api.ts';
import { InferenceLoadingCard } from '../components/InferenceLoadingCard.tsx';
import {
  fmtLatency,
  fmtNum,
  fmtRtfSpeed,
  labelEngine,
  labelModule,
  labelTier,
} from '../labels.ts';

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
  const inFlightRef = useRef(false);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => () => abortRef.current?.abort(), []);

  const ask = async (q?: string) => {
    const query = (q ?? question).trim();
    if (!query || inFlightRef.current) return;
    inFlightRef.current = true;
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    setQuestion(query);
    setBusy(true);
    setError(null);
    try {
      setRes(
        await showcaseApi.semanticQa(
          { question: query, corpus, top_k: 4, use_llm: true },
          ctrl.signal,
        ),
      );
      onRunComplete();
    } catch (e) {
      if (isAbortError(e)) return;
      setError(e instanceof Error ? e.message : 'Q&A 요청에 실패했습니다.');
    } finally {
      if (abortRef.current === ctrl) abortRef.current = null;
      inFlightRef.current = false;
      setBusy(false);
    }
  };

  return (
    <>
      <div className="stage__head">
        <div>
          <h1 className="stage__title">회의록 AI 근거 Q&A</h1>
          <p className="stage__sub">
            과거 회의록에서 의미 기반으로 근거를 찾고, 근거가 부족하면 지어내지 않고 솔직히 답합니다
          </p>
        </div>
      </div>

      <div className="card">
        <div className="row">
          {sampleQuestions.map((sq, i) => (
            <button
              key={i}
              type="button"
              className="btn btn--sm"
              disabled={busy}
              onClick={() => void ask(sq)}
            >
              {sq}
            </button>
          ))}
        </div>
        <form
          className="row"
          onSubmit={(e) => {
            e.preventDefault();
            void ask();
          }}
        >
          <label className="sr-only" htmlFor="qa-question-input">
            과거 회의록 질문
          </label>
          <input
            id="qa-question-input"
            type="text"
            className="input"
            style={{ flex: 1, minWidth: 200 }}
            value={question}
            onChange={(e) => setQuestion(e.target.value)}
            placeholder="과거 회의록에 자연어로 질문해 보세요 (Enter 전송)"
          />
          <button
            type="submit"
            className="btn btn--primary"
            disabled={busy || !question.trim()}
          >
            {busy ? '탐색 중…' : '근거 질문'}
          </button>
        </form>

        {corpus.length > 0 && (
          <details className="corpus-preview">
            <summary className="corpus-preview__summary">
              검색 대상 회의록 발언 미리보기 ({corpus.length}건)
            </summary>
            <div className="seg-list" style={{ marginTop: 8, maxHeight: 220 }}>
              {corpus.map((item, idx) => (
                <div key={idx} className="seg-row">
                  <div className="seg-row__head">
                    <span>
                      <strong>{String(item.speaker ?? '발언자')}</strong> ·{' '}
                      {String(item.meeting_title ?? '회의')}
                    </span>
                    <span className="mono muted">#{String(item.utterance_id ?? idx + 1)}</span>
                  </div>
                  <p className="seg-row__text">{String(item.text ?? '')}</p>
                </div>
              ))}
            </div>
          </details>
        )}

        <div role="alert" aria-live="assertive" className="alert-slot">
          {error && <div className="err-box">{error}</div>}
        </div>
      </div>

      {busy && (
        <InferenceLoadingCard
          label="근거 발언 탐색 및 답변 생성 중…"
          onCancel={() => abortRef.current?.abort()}
        />
      )}

      {res && !busy && (
        <div className="card">
          <div className="row">
            <span className={`badge ${res.grounded ? 'badge--ok' : 'badge--warn'}`}>
              {res.grounded ? '근거 확인됨' : '근거 없음'}
            </span>
            <span className="badge badge--accent">{labelEngine(res.embedding_engine)}</span>
            <span className="badge mono">{fmtLatency(res.latency_ms)}</span>
          </div>
          <p style={{ margin: 0, fontSize: 16, lineHeight: 1.65 }}>{res.answer}</p>
          {res.citations.length > 0 && (
            <div className="seg-list">
              {res.citations.map((c) => (
                <div key={c.utterance_id} className="seg-row">
                  <div className="seg-row__head">
                    <span>
                      <strong>{c.speaker}</strong> · {c.meeting_title}
                    </span>
                    <span className="badge badge--accent mono">
                      #{c.utterance_id} · 관련도 {Math.round(c.similarity * 100)}%
                    </span>
                  </div>
                  <p className="seg-row__text">“{c.text}”</p>
                </div>
              ))}
            </div>
          )}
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
  const [briefBusy, setBriefBusy] = useState(false);
  const [draftBusy, setDraftBusy] = useState(false);
  const [briefError, setBriefError] = useState<string | null>(null);
  const [draftError, setDraftError] = useState<string | null>(null);
  const briefAbortRef = useRef<AbortController | null>(null);
  const draftAbortRef = useRef<AbortController | null>(null);

  useEffect(
    () => () => {
      briefAbortRef.current?.abort();
      draftAbortRef.current?.abort();
    },
    [],
  );

  const runBrief = async () => {
    if (briefBusy) return;
    briefAbortRef.current?.abort();
    const ctrl = new AbortController();
    briefAbortRef.current = ctrl;
    setBriefBusy(true);
    setBriefError(null);
    try {
      setBriefRes(
        await showcaseApi.preMeetingBrief(
          preset?.brief_input ?? { project_name: 'TeamFlow' },
          ctrl.signal,
        ),
      );
      onRunComplete();
    } catch (e) {
      if (isAbortError(e)) return;
      setBriefError(e instanceof Error ? e.message : '브리핑 생성에 실패했습니다.');
    } finally {
      if (briefAbortRef.current === ctrl) briefAbortRef.current = null;
      setBriefBusy(false);
    }
  };

  const runDraft = async () => {
    if (draftBusy || !chatText.trim()) return;
    draftAbortRef.current?.abort();
    const ctrl = new AbortController();
    draftAbortRef.current = ctrl;
    setDraftBusy(true);
    setDraftError(null);
    try {
      setDraftRes(
        await showcaseApi.chatToTaskDraft(
          {
            message_text: chatText,
            existing_tasks: preset?.existing_tasks ?? [],
            member_names: preset?.member_names ?? ['김민수', '이하늘', '박서연'],
          },
          ctrl.signal,
        ),
      );
      onRunComplete();
    } catch (e) {
      if (isAbortError(e)) return;
      setDraftError(e instanceof Error ? e.message : '업무 초안 추출에 실패했습니다.');
    } finally {
      if (draftAbortRef.current === ctrl) draftAbortRef.current = null;
      setDraftBusy(false);
    }
  };

  return (
    <>
      <div className="stage__head">
        <div>
          <h1 className="stage__title">회의 전 30초 브리핑 · 채팅→업무 초안</h1>
          <p className="stage__sub">미해결·지연 업무 자동 요약과 채팅 업무 변환 시 유사 업무 중복 알림</p>
        </div>
      </div>

      <div className="grid-2">
        <div className="card">
          <div className="row" style={{ justifyContent: 'space-between' }}>
            <strong>회의 전 30초 브리핑</strong>
            <button
              type="button"
              className="btn btn--primary btn--sm"
              disabled={briefBusy}
              onClick={() => void runBrief()}
            >
              {briefBusy ? '생성 중…' : '브리핑 생성'}
            </button>
          </div>
          <div role="alert" aria-live="assertive" className="alert-slot">
            {briefError && <div className="err-box">{briefError}</div>}
          </div>
          {briefBusy ? (
            <InferenceLoadingCard
              label="회의 전 30초 브리핑 생성 중…"
              onCancel={() => briefAbortRef.current?.abort()}
            />
          ) : briefRes ? (
            <>
              <div className="row">
                <span className="badge badge--accent">{briefRes.headline}</span>
                <span className="badge mono">{fmtLatency(briefRes.latency_ms)}</span>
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
            <button
              type="button"
              className="btn btn--primary btn--sm"
              disabled={draftBusy || !chatText.trim()}
              onClick={() => void runDraft()}
            >
              {draftBusy ? '추출 중…' : '초안 추출'}
            </button>
          </div>
          <label className="sr-only" htmlFor="assist-chat-input">
            업무로 변환할 채팅 메시지
          </label>
          <textarea
            id="assist-chat-input"
            className="textarea"
            style={{ minHeight: 84 }}
            value={chatText}
            onChange={(e) => setChatText(e.target.value)}
            placeholder="채팅 메시지를 입력해 주세요"
          />
          <div role="alert" aria-live="assertive" className="alert-slot">
            {draftError && <div className="err-box">{draftError}</div>}
          </div>
          {draftBusy ? (
            <InferenceLoadingCard
              label="업무 초안·중복 여부 분석 중…"
              onCancel={() => draftAbortRef.current?.abort()}
            />
          ) : (
            draftRes && (
              <div className="seg-row">
                <strong>제목 제안: {draftRes.suggested_title}</strong>
                <div className="row">
                  {draftRes.suggested_assignee_hint && (
                    <span className="badge">담당 제안: {draftRes.suggested_assignee_hint}</span>
                  )}
                  {draftRes.suggested_due_date && (
                    <span className="badge badge--accent">마감 제안: {draftRes.suggested_due_date}</span>
                  )}
                  <span className="badge mono">{fmtLatency(draftRes.latency_ms)}</span>
                </div>
                {draftRes.has_duplicate_warning && (
                  <div className="row" style={{ marginTop: 6 }}>
                    <span className="badge badge--warn">
                      비슷한 업무가 이미 있어요:{' '}
                      {draftRes.similar_existing_tasks
                        .map((t) => `${t.title} (유사도 ${Math.round(t.similarity * 100)}%)`)
                        .join(', ')}
                    </span>
                  </div>
                )}
              </div>
            )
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
  onSelectRun,
  canUnload = true,
}: {
  gpu: GpuStatus | null;
  runs: RunSummary[];
  onUnload: (slot: string | null) => Promise<void>;
  onSelectRun: (runId: string) => void;
  canUnload?: boolean;
}) {
  const [unloadingSlot, setUnloadingSlot] = useState<string | null>(null);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const pct =
    gpu && gpu.gpu.vram_total_mb > 0
      ? Math.max(0, Math.min(100, Math.round((gpu.gpu.vram_used_mb / gpu.gpu.vram_total_mb) * 100)))
      : 0;
  const loadedModels = gpu?.loaded_models ?? [];
  const deviceTitle = gpu?.gpu.available
    ? gpu.gpu.device_name || '로컬 GPU'
    : 'CPU 모드';

  const triggerUnload = async (slot: string | null, label: string) => {
    if (unloadingSlot !== null) return;
    if (
      !window.confirm(
        slot === null
          ? '메모리에 올라온 모든 AI 모델을 해제할까요? 다음 실행 시 다시 로드됩니다.'
          : `'${label}' 모델을 GPU 메모리에서 해제할까요?`,
      )
    ) {
      return;
    }
    setUnloadingSlot(slot ?? '__all__');
    setErrorMsg(null);
    setStatusMsg(null);
    try {
      await onUnload(slot);
      setStatusMsg(
        slot === null
          ? '적재된 AI 모델을 모두 해제했습니다.'
          : `'${label}' 모델을 해제했습니다.`,
      );
    } catch (e) {
      setErrorMsg(e instanceof Error ? e.message : '모델 해제에 실패했습니다.');
    } finally {
      setUnloadingSlot(null);
    }
  };

  return (
    <>
      <div className="stage__head">
        <div>
          <h1 className="stage__title">{deviceTitle} · 성능 모니터</h1>
          <p className="stage__sub">공유 로컬 AI 허브의 실시간 GPU 메모리 상태와 실행 속도 기록</p>
        </div>
        {canUnload ? (
          <button
            type="button"
            className="btn"
            disabled={unloadingSlot !== null || loadedModels.length === 0}
            onClick={() => void triggerUnload(null, '전체')}
          >
            {unloadingSlot === '__all__' ? '해제 중…' : '적재 모델 전체 해제'}
          </button>
        ) : (
          <span className="badge badge--accent" title="전시 보호 모드에서는 GPU 모델 해제가 잠겨 있습니다">
            전시 보호 모드 · 모델 상주 유지
          </span>
        )}
      </div>

      <div role="alert" aria-live="assertive" className="alert-slot">
        {errorMsg && <div className="err-box">{errorMsg}</div>}
      </div>
      {statusMsg && (
        <div className="ok-box" role="status">
          {statusMsg}
        </div>
      )}

      <div className="grid-2">
        <div className="card">
          <strong>하드웨어 상태</strong>
          <div className="stat-grid">
            <div className="stat">
              <span className="stat__k">장치</span>
              <span className="stat__v">{gpu?.gpu.device_name ?? '확인 중'}</span>
            </div>
            <div className="stat">
              <span className="stat__k">GPU 메모리</span>
              <span className="stat__v" style={{ whiteSpace: 'nowrap' }}>
                {gpu
                  ? `${fmtNum(gpu.gpu.vram_used_mb)} / ${fmtNum(gpu.gpu.vram_total_mb)} MB`
                  : '-'}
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
          <div
            className="gpu-bar"
            role="progressbar"
            aria-label="GPU 메모리 사용률"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={pct}
          >
            <div className="gpu-bar__fill" style={{ width: `${pct}%` }} />
          </div>
        </div>

        <div className="card">
          <strong>현재 메모리에 올라온 AI 모델 ({loadedModels.length}개)</strong>
          <div className="seg-list">
            {loadedModels.length === 0 ? (
              <span className="muted" style={{ fontSize: 13 }}>
                아직 적재된 모델이 없습니다. AI 모듈을 실행하면 자동으로 로드됩니다.
              </span>
            ) : (
              loadedModels.map((m) => (
                <div key={m.slot} className="seg-row">
                  <div className="seg-row__head">
                    <strong>{m.model_name}</strong>
                    {canUnload && (
                      <button
                        type="button"
                        className="btn btn--sm"
                        disabled={unloadingSlot !== null}
                        onClick={() => void triggerUnload(m.slot, m.model_name)}
                      >
                        {unloadingSlot === m.slot ? '해제 중…' : '해제'}
                      </button>
                    )}
                  </div>
                  <span className="mono muted" style={{ fontSize: 12 }}>
                    {labelTier(m.tier)} · 약 {fmtNum(m.estimated_vram_mb)}MB · 유휴 {Math.round(m.idle_sec)}초
                  </span>
                </div>
              ))
            )}
          </div>
        </div>
      </div>

      <div className="card">
        <div className="row" style={{ justifyContent: 'space-between' }}>
          <strong>최근 실행 속도 기록 ({runs.length}건)</strong>
          <span className="muted" style={{ fontSize: 12 }}>
            항목을 클릭하면 상세 결과와 내보내기를 볼 수 있습니다
          </span>
        </div>
        <div className="seg-list">
          {runs.length === 0 ? (
            <span className="muted" style={{ fontSize: 13 }}>
              아직 실행 기록이 없습니다. 각 체험 탭에서 AI를 실행해 보세요.
            </span>
          ) : (
            runs.map((r) => {
              const rtfClass =
                r.rtf === null
                  ? 'badge--ok'
                  : r.rtf < 1
                    ? 'badge--ok'
                    : r.rtf <= 2
                      ? 'badge--warn'
                      : 'badge--danger';
              const rtfHint =
                r.rtf === null
                  ? undefined
                  : `실시간 배속(RTF ${r.rtf.toFixed(2)}): 1.0 미만이면 오디오 길이보다 빠르게 처리됨`;
              return (
                <button
                  key={r.id}
                  type="button"
                  className="seg-row seg-row--btn"
                  onClick={() => onSelectRun(r.id)}
                >
                  <div className="seg-row__head">
                    <div className="row">
                      <span className="badge badge--accent">{labelModule(r.module_type)}</span>
                      <span className="mono" style={{ fontSize: 12 }}>
                        {labelEngine(r.model_name)}
                      </span>
                    </div>
                    <span className={`badge mono ${rtfClass}`} title={rtfHint}>
                      {fmtLatency(r.latency_ms)}
                      {r.rtf != null && r.rtf > 0 ? ` · ${fmtRtfSpeed(r.rtf)}` : ''}
                    </span>
                  </div>
                </button>
              );
            })
          )}
        </div>
      </div>
    </>
  );
}
