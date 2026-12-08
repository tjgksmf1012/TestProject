import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react';
import {
  showcaseApi,
  type GpuStatus,
  type RunDetailBundle,
  type RunSummary,
} from './api.ts';
import type { ScriptUtterance } from './labs/MeetingLabs.tsx';
import { fmtLatency, fmtNum, labelEngine, labelModule } from './labels.ts';

// PERF-004: React.lazy 코드 분할 + UX-005: 방문한 탭은 hidden 으로 마운트 상태 보존
const FileSttLab = lazy(() =>
  import('./labs/FileSttLab.tsx').then((m) => ({ default: m.FileSttLab })),
);
const LiveCaptionLab = lazy(() =>
  import('./labs/LiveCaptionLab.tsx').then((m) => ({ default: m.LiveCaptionLab })),
);
const TranslateLab = lazy(() =>
  import('./labs/TranslateLab.tsx').then((m) => ({ default: m.TranslateLab })),
);
const MeetingLabs = lazy(() =>
  import('./labs/MeetingLabs.tsx').then((m) => ({ default: m.MeetingLabs })),
);
const SemanticQaLab = lazy(() =>
  import('./labs/QaAndAssistLabs.tsx').then((m) => ({ default: m.SemanticQaLab })),
);
const SmartAssistLab = lazy(() =>
  import('./labs/QaAndAssistLabs.tsx').then((m) => ({ default: m.SmartAssistLab })),
);
const GpuMonitorLab = lazy(() =>
  import('./labs/QaAndAssistLabs.tsx').then((m) => ({ default: m.GpuMonitorLab })),
);

type LabId =
  | 'file-stt'
  | 'live-caption'
  | 'translate'
  | 'meeting'
  | 'utterance'
  | 'inefficiency'
  | 'qa'
  | 'assist'
  | 'gpu';

// VIS-014: AI-01 → AI-09 순번 정렬 + COPY-037/048 용어 통일
const NAV_ITEMS: ReadonlyArray<{ id: LabId; label: string; code: string; hash: string }> = [
  { id: 'file-stt', label: '파일 변환·발언자 구분', code: 'AI-01', hash: '#ai-01' },
  { id: 'live-caption', label: '실시간 자막·번역', code: 'AI-02', hash: '#ai-02' },
  { id: 'translate', label: 'AI 번역·비교', code: 'AI-03', hash: '#ai-03' },
  { id: 'meeting', label: '회의 종합 분석', code: 'AI-04', hash: '#ai-04' },
  { id: 'utterance', label: '13종 발언 분류', code: 'AI-05', hash: '#ai-05' },
  { id: 'inefficiency', label: '비효율 회의 탐지', code: 'AI-06', hash: '#ai-06' },
  { id: 'qa', label: 'AI 근거 Q&A', code: 'AI-07', hash: '#ai-07' },
  { id: 'assist', label: '브리핑·업무 초안', code: 'AI-08', hash: '#ai-08' },
  { id: 'gpu', label: 'GPU · 성능 모니터', code: 'AI-09', hash: '#ai-09' },
];

function labFromHash(hash: string): LabId {
  const clean = hash.trim().toLowerCase();
  const matched = NAV_ITEMS.find((item) => item.hash === clean);
  return matched ? matched.id : 'live-caption';
}

function readInitialTheme(): 'dark' | 'light' {
  try {
    const saved = window.localStorage.getItem('tf_showcase_theme');
    if (saved === 'light' || saved === 'dark') return saved;
  } catch {
    /* ignore */
  }
  return 'dark';
}

export default function App() {
  const [active, setActive] = useState<LabId>(() => labFromHash(window.location.hash));
  const [visited, setVisited] = useState<Set<LabId>>(
    () => new Set([labFromHash(window.location.hash)]),
  );
  const [theme, setTheme] = useState<'dark' | 'light'>(readInitialTheme);
  const [gpu, setGpu] = useState<GpuStatus | null>(null);
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [offline, setOffline] = useState(false);
  const [telemetryOpen, setTelemetryOpen] = useState(false);
  const [presets, setPresets] = useState<Record<string, any>>({});
  const [sampleAudioFiles, setSampleAudioFiles] = useState<string[]>([]);
  const [transferredUtts, setTransferredUtts] = useState<ScriptUtterance[] | null>(null);
  const [transferredNonce, setTransferredNonce] = useState(0);

  // UX-006: 실행 기록 상세 모달 상태
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [selectedRunDetail, setSelectedRunDetail] = useState<RunDetailBundle | null>(null);
  const [runDetailLoading, setRunDetailLoading] = useState(false);
  const [runDetailError, setRunDetailError] = useState<string | null>(null);
  const modalCloseRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try {
      window.localStorage.setItem('tf_showcase_theme', theme);
    } catch {
      /* ignore */
    }
  }, [theme]);

  const selectLab = useCallback((id: LabId) => {
    setActive(id);
    setVisited((prev) => (prev.has(id) ? prev : new Set([...prev, id])));
    const item = NAV_ITEMS.find((x) => x.id === id);
    if (item && window.location.hash !== item.hash) {
      window.history.replaceState(null, '', item.hash);
    }
  }, []);

  useEffect(() => {
    const onHashChange = () => {
      const next = labFromHash(window.location.hash);
      setActive(next);
      setVisited((prev) => (prev.has(next) ? prev : new Set([...prev, next])));
    };
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, []);

  const refreshGpu = useCallback(async () => {
    try {
      const g = await showcaseApi.gpuStatus();
      setGpu(g);
      setOffline(false);
    } catch {
      setOffline(true);
    }
  }, []);

  const refreshRuns = useCallback(async () => {
    try {
      const r = await showcaseApi.runs();
      setRuns(r.runs);
    } catch {
      /* keep last known runs */
    }
  }, []);

  const refreshAll = useCallback(async () => {
    await Promise.all([refreshGpu(), refreshRuns()]);
  }, [refreshGpu, refreshRuns]);

  useEffect(() => {
    void showcaseApi
      .presets()
      .then((res) => {
        setPresets(res.presets ?? {});
        setSampleAudioFiles(res.sample_audio_files ?? []);
      })
      .catch(() => setOffline(true));
    void refreshAll();

    // PERF-003: 탭 숨김 시 폴링 일시정지 + 4초 주기에서는 /gpu/status 만 조회 (/runs 제거)
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') {
        void refreshGpu();
      }
    }, 4000);
    const onVis = () => {
      if (document.visibilityState === 'visible') {
        void refreshGpu();
      }
    };
    document.addEventListener('visibilitychange', onVis);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVis);
    };
  }, [refreshAll, refreshGpu]);

  const openRunDetail = useCallback(async (runId: string) => {
    setSelectedRunId(runId);
    setSelectedRunDetail(null);
    setRunDetailError(null);
    setRunDetailLoading(true);
    try {
      const bundle = await showcaseApi.runDetail(runId);
      setSelectedRunDetail(bundle);
    } catch (e) {
      setRunDetailError(e instanceof Error ? e.message : '실행 상세를 불러오지 못했습니다.');
    } finally {
      setRunDetailLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!selectedRunId) return;
    requestAnimationFrame(() => modalCloseRef.current?.focus());
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setSelectedRunId(null);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [selectedRunId]);

  const handleUnload = async (slot: string | null) => {
    await showcaseApi.gpuUnload(slot);
    await refreshGpu();
  };

  const vramPct =
    gpu && gpu.gpu.vram_total_mb > 0
      ? Math.max(0, Math.min(100, Math.round((gpu.gpu.vram_used_mb / gpu.gpu.vram_total_mb) * 100)))
      : 0;
  const gpuShortName = gpu?.gpu.available
    ? (gpu.gpu.device_name || '로컬 GPU').replace(/^NVIDIA\s+GeForce\s+/i, '')
    : 'CPU 모드';
  const hubStatusText =
    gpu?.hub_status === 'busy'
      ? '허브 추론 중 (응답 지연)'
      : gpu?.via_hub
        ? '공유 허브 연결'
        : gpu?.hub_status === 'offline'
          ? '허브 미연결'
          : '로컬 직접';

  const presetSprintUtts: ScriptUtterance[] = presets.sprint_meeting?.utterances ?? [];
  const sprintUtts: ScriptUtterance[] = transferredUtts ?? presetSprintUtts;
  const ineffUtts: ScriptUtterance[] = presets.inefficient_meeting?.utterances ?? [];

  return (
    <div className="studio">
      <a className="skip-link" href="#showcase-main">
        본문으로 바로가기
      </a>

      <aside className="rail" aria-label="AI 체험 모듈 탐색">
        <div>
          <div className="brand-bar">
            <div className="brand">
              <span className="brand__dot" aria-hidden="true" />
              <div>
                <div className="brand__title">TeamFlow AI Studio</div>
                <div className="brand__sub">로컬 GPU 실모델 체험관</div>
              </div>
            </div>
            <div className="row" style={{ gap: 6 }}>
              <button
                type="button"
                className="btn btn--sm theme-btn"
                onClick={() => setTheme((prev) => (prev === 'dark' ? 'light' : 'dark'))}
                aria-label={theme === 'dark' ? '밝은 테마로 전환' : '어두운 테마로 전환'}
                title={theme === 'dark' ? '밝은 테마로 전환' : '어두운 테마로 전환'}
              >
                <span aria-hidden="true">{theme === 'dark' ? '☀' : '☾'}</span>
              </button>
              <button
                type="button"
                className="btn btn--sm mobile-telemetry-btn"
                aria-expanded={telemetryOpen}
                onClick={() => setTelemetryOpen((prev) => !prev)}
              >
                GPU {vramPct}%
              </button>
            </div>
          </div>

          <nav className="rail__nav" aria-label="AI 체험 모듈 목록">
            {NAV_ITEMS.map((item) => (
              <button
                key={item.id}
                type="button"
                className={`nav-btn${active === item.id ? ' is-active' : ''}`}
                aria-current={active === item.id ? 'page' : undefined}
                onClick={() => selectLab(item.id)}
              >
                <span>{item.label}</span>
                <span className="nav-btn__code">{item.code}</span>
              </button>
            ))}
          </nav>
        </div>

        <div className="rail__gpu">
          <div className="row" style={{ justifyContent: 'space-between', fontSize: 12 }}>
            <strong>{gpuShortName}</strong>
            <span className="mono muted">{vramPct}%</span>
          </div>
          <div
            className="gpu-bar"
            role="progressbar"
            aria-label="GPU 메모리 사용률"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={vramPct}
          >
            <div className="gpu-bar__fill" style={{ width: `${vramPct}%` }} />
          </div>
          <div className="mono muted" style={{ fontSize: 11, whiteSpace: 'nowrap' }}>
            {gpu
              ? `${fmtNum(gpu.gpu.vram_used_mb)} / ${fmtNum(gpu.gpu.vram_total_mb)} MB`
              : '연결 확인 중…'}
          </div>
        </div>
      </aside>

      <main id="showcase-main" className="stage" tabIndex={-1}>
        {offline && (
          <div className="offline-banner" role="alert">
            <span>로컬 AI Showcase 서버 연결이 잠시 끊겼습니다.</span>
            <button type="button" className="btn btn--sm" onClick={() => void refreshAll()}>
              다시 연결
            </button>
          </div>
        )}

        <Suspense
          fallback={
            <div className="card" role="status">
              체험 모듈을 불러오는 중입니다…
            </div>
          }
        >
          {visited.has('file-stt') && (
            <div className="lab-panel" hidden={active !== 'file-stt'}>
              <FileSttLab
                sampleAudioFiles={sampleAudioFiles}
                onRunComplete={() => void refreshAll()}
                onSendToAnalysis={(utts) => {
                  setTransferredUtts(utts);
                  setTransferredNonce((n) => n + 1);
                  selectLab('meeting');
                }}
              />
            </div>
          )}

          {visited.has('live-caption') && (
            <div className="lab-panel" hidden={active !== 'live-caption'}>
              <LiveCaptionLab onRunComplete={() => void refreshAll()} />
            </div>
          )}

          {visited.has('translate') && (
            <div className="lab-panel" hidden={active !== 'translate'}>
              <TranslateLab
                samples={presets.translation_samples?.samples ?? []}
                onRunComplete={() => void refreshAll()}
              />
            </div>
          )}

          {visited.has('meeting') && (
            <div className="lab-panel" hidden={active !== 'meeting'}>
              <MeetingLabs
                mode="meeting"
                initialUtterances={sprintUtts}
                presetSprintUtterances={presetSprintUtts}
                inefficientPreset={ineffUtts}
                transferredNonce={transferredNonce}
                onRunComplete={() => void refreshAll()}
              />
            </div>
          )}

          {visited.has('utterance') && (
            <div className="lab-panel" hidden={active !== 'utterance'}>
              <MeetingLabs
                mode="utterance"
                initialUtterances={presetSprintUtts}
                presetSprintUtterances={presetSprintUtts}
                inefficientPreset={ineffUtts}
                transferredNonce={0}
                onRunComplete={() => void refreshAll()}
              />
            </div>
          )}

          {visited.has('inefficiency') && (
            <div className="lab-panel" hidden={active !== 'inefficiency'}>
              <MeetingLabs
                mode="inefficiency"
                initialUtterances={presetSprintUtts}
                presetSprintUtterances={presetSprintUtts}
                inefficientPreset={ineffUtts}
                transferredNonce={0}
                onRunComplete={() => void refreshAll()}
              />
            </div>
          )}

          {visited.has('qa') && (
            <div className="lab-panel" hidden={active !== 'qa'}>
              <SemanticQaLab
                corpus={presets.multi_meeting_corpus?.corpus ?? []}
                sampleQuestions={presets.multi_meeting_corpus?.sample_questions ?? []}
                onRunComplete={() => void refreshAll()}
              />
            </div>
          )}

          {visited.has('assist') && (
            <div className="lab-panel" hidden={active !== 'assist'}>
              <SmartAssistLab
                preset={presets.smart_assist_sample}
                onRunComplete={() => void refreshAll()}
              />
            </div>
          )}

          {visited.has('gpu') && (
            <div className="lab-panel" hidden={active !== 'gpu'}>
              <GpuMonitorLab
                gpu={gpu}
                runs={runs}
                onUnload={handleUnload}
                onSelectRun={(id) => void openRunDetail(id)}
              />
            </div>
          )}
        </Suspense>
      </main>

      <aside
        className={`telemetry${telemetryOpen ? ' is-open' : ''}`}
        aria-label="GPU 상태 및 최근 실행 기록"
      >
        <div className="row" style={{ justifyContent: 'space-between' }}>
          <h2 className="telemetry__title">GPU & 실행 상태</h2>
          {telemetryOpen && (
            <button
              type="button"
              className="btn btn--sm mobile-telemetry-btn"
              onClick={() => setTelemetryOpen(false)}
            >
              접기
            </button>
          )}
        </div>
        <div className="stat-grid">
          <div className="stat">
            <span className="stat__k">여유 메모리</span>
            <span className="stat__v" style={{ whiteSpace: 'nowrap' }}>
              {gpu ? `${fmtNum(gpu.gpu.vram_free_mb)} MB` : '-'}
            </span>
          </div>
          <div className="stat">
            <span className="stat__k">GPU 온도</span>
            <span className="stat__v">
              {gpu?.gpu.temperature_c != null ? `${gpu.gpu.temperature_c}°C` : '-'}
            </span>
          </div>
          <div className="stat">
            <span className="stat__k">적재 모델</span>
            <span className="stat__v">{gpu?.loaded_models.length ?? 0}개</span>
          </div>
          <div className="stat">
            <span className="stat__k">허브 상태</span>
            <span className="stat__v" style={{ fontSize: 12 }}>
              {hubStatusText}
            </span>
          </div>
        </div>

        <h2 className="telemetry__title" style={{ marginTop: 6 }}>
          최근 실행 ({runs.length}건)
        </h2>
        <div className="seg-list" style={{ maxHeight: 'none' }}>
          {runs.length === 0 ? (
            <span className="muted" style={{ fontSize: 12 }}>
              실행 기록이 여기에 쌓입니다.
            </span>
          ) : (
            runs.slice(0, 10).map((r) => (
              <button
                key={r.id}
                type="button"
                className="seg-row seg-row--btn"
                style={{ padding: '8px 10px' }}
                onClick={() => void openRunDetail(r.id)}
              >
                <div className="seg-row__head">
                  <span className="badge badge--accent">{labelModule(r.module_type)}</span>
                  <span className="mono" style={{ fontSize: 11, whiteSpace: 'nowrap' }}>
                    {fmtLatency(r.latency_ms)}
                  </span>
                </div>
                <span
                  className="mono muted"
                  style={{ fontSize: 11, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
                >
                  {labelEngine(r.model_name)}
                </span>
              </button>
            ))
          )}
        </div>
      </aside>

      {selectedRunId && (
        <div
          className="modal-backdrop"
          role="presentation"
          onClick={() => setSelectedRunId(null)}
        >
          <div
            className="modal-card"
            role="dialog"
            aria-modal="true"
            aria-labelledby="run-detail-title"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="row" style={{ justifyContent: 'space-between' }}>
              <h2 id="run-detail-title" style={{ margin: 0, fontSize: 17 }}>
                실행 상세 결과
              </h2>
              <button
                ref={modalCloseRef}
                type="button"
                className="btn btn--sm"
                onClick={() => setSelectedRunId(null)}
              >
                닫기
              </button>
            </div>

            {runDetailLoading && (
              <p className="muted" role="status">
                불러오는 중입니다…
              </p>
            )}
            {runDetailError && <div className="err-box">{runDetailError}</div>}

            {selectedRunDetail && (
              <>
                <div className="row" style={{ justifyContent: 'space-between' }}>
                  <div className="row">
                    <span className="badge badge--accent">
                      {labelModule(selectedRunDetail.run.module_type)}
                    </span>
                    <span className="badge">{labelEngine(selectedRunDetail.run.model_name)}</span>
                    <span className="badge badge--ok mono">
                      {fmtLatency(selectedRunDetail.run.latency_ms)}
                    </span>
                  </div>
                  <div className="row">
                    {selectedRunDetail.segments.length > 0 && (
                      <a
                        className="btn btn--sm"
                        href={`/api/showcase/runs/${selectedRunDetail.run.id}/export?fmt=srt`}
                        download={`${selectedRunDetail.run.id}.srt`}
                      >
                        SRT
                      </a>
                    )}
                    <a
                      className="btn btn--sm"
                      href={`/api/showcase/runs/${selectedRunDetail.run.id}/export?fmt=md`}
                      download={`${selectedRunDetail.run.id}.md`}
                    >
                      Markdown
                    </a>
                    <a
                      className="btn btn--sm"
                      href={`/api/showcase/runs/${selectedRunDetail.run.id}/export?fmt=json`}
                      download={`${selectedRunDetail.run.id}.json`}
                    >
                      JSON
                    </a>
                  </div>
                </div>

                {selectedRunDetail.segments.length > 0 && (
                  <div className="seg-list" style={{ maxHeight: 260 }}>
                    {selectedRunDetail.segments.map((s) => (
                      <div key={s.seq} className="seg-row">
                        <div className="seg-row__head">
                          <strong>{s.speaker}</strong>
                          <span className="mono muted">
                            {s.start_sec.toFixed(1)}s – {s.end_sec.toFixed(1)}s
                          </span>
                        </div>
                        <p className="seg-row__text">{s.text}</p>
                      </div>
                    ))}
                  </div>
                )}

                {selectedRunDetail.translations.length > 0 && (
                  <div className="seg-list" style={{ maxHeight: 240 }}>
                    {selectedRunDetail.translations.map((tr, idx) => (
                      <div key={idx} className="seg-row">
                        <div className="seg-row__head">
                          <span className="badge badge--accent">{labelEngine(tr.engine)}</span>
                          <span className="mono muted">
                            {tr.source_lang} → {tr.target_lang} · {fmtLatency(tr.latency_ms)}
                          </span>
                        </div>
                        <p className="seg-row__text muted" style={{ fontSize: 12 }}>
                          {tr.source_text}
                        </p>
                        <p className="seg-row__text">{tr.translated_text}</p>
                      </div>
                    ))}
                  </div>
                )}

                {selectedRunDetail.artifacts.length > 0 && (
                  <pre className="json-pre">
                    {JSON.stringify(selectedRunDetail.artifacts[0]!.result, null, 2)}
                  </pre>
                )}
              </>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
