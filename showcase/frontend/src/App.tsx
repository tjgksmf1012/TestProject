import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react';
import {
  showcaseApi,
  type GpuStatus,
  type RunDetailBundle,
  type RunSummary,
  type SampleAudioItem,
  type ShowcaseConfig,
} from './api.ts';
import { AttractScreen } from './exhibition/AttractScreen.tsx';
import { ExhibitionHome, type ExhibitionCourseId } from './exhibition/ExhibitionHome.tsx';
import { IdleResetOverlay } from './exhibition/IdleResetOverlay.tsx';
import type { ScriptUtterance } from './labs/MeetingLabs.tsx';
import { fmtLatency, fmtLatencyTransparent, fmtNum, labelEngine, labelModule } from './labels.ts';

// Exhibition Tours (lazy split for crisp first paint)
const MeetingStoryTour = lazy(() =>
  import('./exhibition/MeetingStoryTour.tsx').then((m) => ({ default: m.MeetingStoryTour })),
);
const LiveVoiceTour = lazy(() =>
  import('./exhibition/LiveVoiceTour.tsx').then((m) => ({ default: m.LiveVoiceTour })),
);
const AiAssistantTour = lazy(() =>
  import('./exhibition/AiAssistantTour.tsx').then((m) => ({ default: m.AiAssistantTour })),
);
const LocalGpuStory = lazy(() =>
  import('./exhibition/LocalGpuStory.tsx').then((m) => ({ default: m.LocalGpuStory })),
);

// Expert 9-Lab Workbench (React.lazy + hidden mount preservation)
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

type ExhibitionView = 'attract' | 'home' | ExhibitionCourseId;
type AppMode = 'exhibition' | 'expert';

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

const EXHIBITION_COURSES: ReadonlyArray<{
  id: ExhibitionCourseId;
  num: string;
  shortLabel: string;
  hash: string;
}> = [
  { id: 'meeting', num: '01', shortLabel: '회의 정리', hash: '#tour-meeting' },
  { id: 'voice', num: '02', shortLabel: '자막·번역', hash: '#tour-voice' },
  { id: 'assistant', num: '03', shortLabel: '근거 Q&A', hash: '#tour-assistant' },
  { id: 'gpu', num: '04', shortLabel: '내 PC GPU', hash: '#tour-gpu' },
];

const DEFAULT_CONFIG: ShowcaseConfig = {
  kiosk_default: true,
  idle_timeout_sec: 105,
  idle_countdown_sec: 15,
  allow_gpu_unload: false,
  teamflow_app_url: 'http://127.0.0.1:8811/app/',
};

interface ParsedRoute {
  mode: AppMode;
  exView: ExhibitionView;
  lab: LabId;
  explicit: boolean;
}

function parseRouteFromHash(hash: string): ParsedRoute {
  const clean = hash.trim().toLowerCase();
  const matchedLab = NAV_ITEMS.find((item) => item.hash === clean);
  if (matchedLab) {
    return { mode: 'expert', exView: 'home', lab: matchedLab.id, explicit: true };
  }
  if (clean === '#expert') {
    return { mode: 'expert', exView: 'home', lab: 'file-stt', explicit: true };
  }
  if (clean === '#attract') {
    return { mode: 'exhibition', exView: 'attract', lab: 'file-stt', explicit: true };
  }
  if (clean === '#home') {
    return { mode: 'exhibition', exView: 'home', lab: 'file-stt', explicit: true };
  }
  const matchedCourse = EXHIBITION_COURSES.find((c) => c.hash === clean);
  if (matchedCourse) {
    return { mode: 'exhibition', exView: matchedCourse.id, lab: 'file-stt', explicit: true };
  }
  return { mode: 'exhibition', exView: 'attract', lab: 'file-stt', explicit: false };
}

function hashForExhibition(view: ExhibitionView): string {
  if (view === 'attract') return '#attract';
  if (view === 'home') return '#home';
  return EXHIBITION_COURSES.find((c) => c.id === view)?.hash ?? '#home';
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

function isAdminQuery(): boolean {
  try {
    return new URLSearchParams(window.location.search).get('admin') === '1';
  } catch {
    return false;
  }
}

function summarizeArtifact(art: Record<string, unknown>): string | null {
  if (typeof art.answer === 'string' && art.answer.trim()) return art.answer.trim();
  if (typeof art.summary === 'string' && art.summary.trim()) return art.summary.trim();
  if (typeof art.headline === 'string' && art.headline.trim()) return art.headline.trim();
  if (typeof art.suggested_title === 'string' && art.suggested_title.trim()) {
    return `제안 할 일: ${art.suggested_title.trim()}`;
  }
  if (typeof art.signal_count === 'number') {
    return `총 ${art.signal_count}건의 회의 흐름 관찰 신호가 기록되었습니다.`;
  }
  return null;
}

export default function App() {
  const initialRoute = parseRouteFromHash(window.location.hash);
  const [mode, setMode] = useState<AppMode>(initialRoute.mode);
  const [exView, setExView] = useState<ExhibitionView>(initialRoute.exView);
  const [active, setActive] = useState<LabId>(initialRoute.lab);
  const [visited, setVisited] = useState<Set<LabId>>(() => new Set([initialRoute.lab]));
  const [sessionEpoch, setSessionEpoch] = useState(0);
  const [autoRunMeetingNonce, setAutoRunMeetingNonce] = useState(0);
  const [config, setConfig] = useState<ShowcaseConfig>(DEFAULT_CONFIG);
  const [theme, setTheme] = useState<'dark' | 'light'>(readInitialTheme);
  const [gpu, setGpu] = useState<GpuStatus | null>(null);
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [offline, setOffline] = useState(false);
  const [telemetryOpen, setTelemetryOpen] = useState(false);
  const [presets, setPresets] = useState<Record<string, any>>({});
  const [sampleAudioFiles, setSampleAudioFiles] = useState<string[]>([]);
  const [sampleAudioCatalog, setSampleAudioCatalog] = useState<SampleAudioItem[]>([]);
  const [transferredUtts, setTransferredUtts] = useState<ScriptUtterance[] | null>(null);
  const [transferredNonce, setTransferredNonce] = useState(0);

  // Run Detail Modal state (shared across Exhibition Course 4 & Expert Workbench)
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [selectedRunDetail, setSelectedRunDetail] = useState<RunDetailBundle | null>(null);
  const [runDetailLoading, setRunDetailLoading] = useState(false);
  const [runDetailError, setRunDetailError] = useState<string | null>(null);
  const modalCardRef = useRef<HTMLDivElement | null>(null);
  const modalCloseRef = useRef<HTMLButtonElement | null>(null);
  const prevModalFocusRef = useRef<HTMLElement | null>(null);
  const stepNavRef = useRef<HTMLElement | null>(null);
  const initialExplicitRef = useRef(initialRoute.explicit);
  const isAdmin = isAdminQuery();

  // UX-04: 모바일 가로 스크롤 코스 탭에서 활성 코스('04 로컬 GPU' 등)가 잘리지 않도록 자동 스크롤
  useEffect(() => {
    const nav = stepNavRef.current;
    if (!nav) return;
    const activePill = nav.querySelector<HTMLElement>('.ex-step-pill.is-active');
    activePill?.scrollIntoView({ inline: 'nearest', block: 'nearest' });
  }, [exView, mode]);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try {
      window.localStorage.setItem('tf_showcase_theme', theme);
    } catch {
      /* ignore */
    }
  }, [theme]);

  // QA-08: pushState 를 사용해 브라우저 뒤로가기 시 이전 화면으로 자연스럽게 복귀
  const navigateExhibition = useCallback((view: ExhibitionView) => {
    setMode('exhibition');
    setExView(view);
    const nextHash = hashForExhibition(view);
    if (window.location.hash !== nextHash) {
      window.history.pushState(null, '', nextHash);
    }
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }, []);

  const selectLab = useCallback((id: LabId) => {
    setMode('expert');
    setActive(id);
    setVisited((prev) => (prev.has(id) ? prev : new Set([...prev, id])));
    const item = NAV_ITEMS.find((x) => x.id === id);
    if (item && window.location.hash !== item.hash) {
      window.history.pushState(null, '', item.hash);
    }
  }, []);

  useEffect(() => {
    const syncFromLocation = () => {
      const next = parseRouteFromHash(window.location.hash);
      setMode(next.mode);
      if (next.mode === 'exhibition') {
        setExView(next.exView);
      } else {
        setActive(next.lab);
        setVisited((prev) => (prev.has(next.lab) ? prev : new Set([...prev, next.lab])));
      }
    };
    window.addEventListener('hashchange', syncFromLocation);
    window.addEventListener('popstate', syncFromLocation);
    return () => {
      window.removeEventListener('hashchange', syncFromLocation);
      window.removeEventListener('popstate', syncFromLocation);
    };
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

  const handleRunComplete = useCallback(() => {
    void refreshAll();
  }, [refreshAll]);

  useEffect(() => {
    void showcaseApi
      .config()
      .then((cfg) => {
        setConfig(cfg);
        if (!initialExplicitRef.current && !cfg.kiosk_default) {
          setMode('expert');
        }
      })
      .catch(() => undefined);

    void showcaseApi
      .presets()
      .then((res) => {
        setPresets(res.presets ?? {});
        setSampleAudioFiles(res.sample_audio_files ?? []);
        setSampleAudioCatalog(res.sample_audio_catalog ?? []);
      })
      .catch(() => setOffline(true));

    void refreshAll();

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

  // QA-01: 유휴 자동 초기화, 로고 클릭, 수동 초기화 버튼 모두 세션 쿠키 교체 + 상태 완전 초기화
  const handleResetSession = useCallback(() => {
    void showcaseApi.resetSession().catch(() => undefined);
    setRuns([]);
    setSelectedRunId(null);
    setSelectedRunDetail(null);
    setTransferredUtts(null);
    setTransferredNonce(0);
    setAutoRunMeetingNonce(0);
    setVisited(new Set(['file-stt']));
    setActive('file-stt');
    setSessionEpoch((e) => e + 1);
    setMode('exhibition');
    setExView('attract');
    if (window.location.hash !== '#attract') {
      window.history.pushState(null, '', '#attract');
    }
    window.scrollTo({ top: 0 });
  }, []);

  const handleQuickStartMeeting = useCallback(() => {
    setAutoRunMeetingNonce((n) => n + 1);
    navigateExhibition('meeting');
  }, [navigateExhibition]);

  const openRunDetail = useCallback(async (runId: string) => {
    prevModalFocusRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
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

  // QA-09: 실행 상세 모달 포커스 트랩 및 닫힘 시 트리거 버튼으로 초점 복귀
  useEffect(() => {
    if (!selectedRunId) return;
    requestAnimationFrame(() => modalCloseRef.current?.focus());
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setSelectedRunId(null);
        return;
      }
      if (e.key !== 'Tab' || !modalCardRef.current) return;
      const focusables = Array.from(
        modalCardRef.current.querySelectorAll<HTMLElement>(
          'button:not([disabled]), a[href], summary, input:not([disabled]), [tabindex]:not([tabindex="-1"])',
        ),
      );
      if (focusables.length === 0) return;
      const first = focusables[0]!;
      const last = focusables[focusables.length - 1]!;
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('keydown', onKey);
      prevModalFocusRef.current?.focus();
    };
  }, [selectedRunId]);

  const handleUnload = async (slot: string | null) => {
    await showcaseApi.gpuUnload(slot);
    await refreshGpu();
  };

  const toggleTheme = () => setTheme((prev) => (prev === 'dark' ? 'light' : 'dark'));

  const vramPct =
    gpu && gpu.gpu.vram_total_mb > 0
      ? Math.max(0, Math.min(100, Math.round((gpu.gpu.vram_used_mb / gpu.gpu.vram_total_mb) * 100)))
      : 0;
  const gpuShortName =
    gpu === null
      ? 'GPU 확인 중…'
      : gpu.gpu.available
        ? (gpu.gpu.device_name || '내 PC 그래픽카드').replace(/^NVIDIA\s+GeForce\s+/i, '')
        : 'CPU 모드';
  const hubStatusText =
    gpu?.hub_status === 'busy'
      ? '허브 추론 중 (응답 지연)'
      : gpu?.via_hub
        ? '공유 허브 연결'
        : gpu?.hub_status === 'offline'
          ? '허브 미연결'
          : '로컬 직접';

  // Expert Lab presets (engineering / judge depth)
  const presetSprintUtts: ScriptUtterance[] = presets.sprint_meeting?.utterances ?? [];
  const sprintUtts: ScriptUtterance[] = transferredUtts ?? presetSprintUtts;
  const ineffUtts: ScriptUtterance[] = presets.inefficient_meeting?.utterances ?? [];

  // Exhibition Mode presets (QA-03: everyday jargon-free team scenarios)
  const exMeetingUtts: ScriptUtterance[] =
    presets.exhibition_meeting?.utterances ?? presetSprintUtts;
  const exIneffUtts: ScriptUtterance[] =
    presets.exhibition_inefficient?.utterances ?? ineffUtts;
  const exQaCorpus =
    presets.exhibition_qa_corpus?.corpus ?? presets.multi_meeting_corpus?.corpus ?? [];
  const exQaQuestions =
    presets.exhibition_qa_corpus?.sample_questions ??
    presets.multi_meeting_corpus?.sample_questions ??
    [];
  const exAssistPreset = presets.exhibition_assist ?? presets.smart_assist_sample;

  const canUnloadGpu = config.allow_gpu_unload;
  const idleActive =
    !isAdmin && config.idle_timeout_sec > 0 && !(mode === 'exhibition' && exView === 'attract');

  const firstArtifactSummary =
    selectedRunDetail && selectedRunDetail.artifacts.length > 0
      ? summarizeArtifact(selectedRunDetail.artifacts[0]!.result)
      : null;

  const runDetailModal = selectedRunId ? (
    <div
      className="modal-backdrop"
      role="presentation"
      onClick={() => setSelectedRunId(null)}
    >
      <div
        ref={modalCardRef}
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
                  {fmtLatencyTransparent(selectedRunDetail.run.latency_ms, {
                    kind:
                      selectedRunDetail.run.module_type === 'pre_meeting_brief'
                        ? 'rule'
                        : selectedRunDetail.run.module_type === 'semantic_qa' ||
                            selectedRunDetail.run.module_type === 'inefficiency' ||
                            selectedRunDetail.run.module_type === 'chat_to_task'
                          ? 'search'
                          : 'gpu',
                  })}
                </span>
              </div>
              <div className="row">
                {selectedRunDetail.segments.length > 0 && (
                  <a
                    className="btn btn--sm"
                    href={`/api/showcase/runs/${selectedRunDetail.run.id}/export?fmt=srt`}
                    download={`${selectedRunDetail.run.id}.srt`}
                  >
                    자막(.srt)
                  </a>
                )}
                <a
                  className="btn btn--sm"
                  href={`/api/showcase/runs/${selectedRunDetail.run.id}/export?fmt=md`}
                  download={`${selectedRunDetail.run.id}.md`}
                >
                  문서(.md)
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

            {firstArtifactSummary && (
              <div className="ex-answer-box">
                <span className="field-inline__label">핵심 결과 요약</span>
                <p style={{ margin: '6px 0 0', fontSize: 15, lineHeight: 1.6 }}>
                  {firstArtifactSummary}
                </p>
              </div>
            )}

            {selectedRunDetail.segments.length > 0 && (
              <div className="seg-list" style={{ maxHeight: 260 }}>
                {selectedRunDetail.segments.map((s) => (
                  <div key={s.seq} className="seg-row">
                    <div className="seg-row__head">
                      <strong>{s.speaker}</strong>
                      <span className="mono muted">
                        {s.start_sec.toFixed(1)}초 – {s.end_sec.toFixed(1)}초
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

            {/* P2-04: 파일 전사·번역·분석 등 모든 실행 유형에 원문 JSON 인라인 토글 일관 제공 */}
            {mode === 'exhibition' ? (
              <details className="ex-details">
                <summary>개발자 · 심사위원용 원문 데이터(JSON) 보기</summary>
                <div className="ex-details__body">
                  <pre className="json-pre">
                    {JSON.stringify(
                      selectedRunDetail.artifacts[0]?.result ?? selectedRunDetail,
                      null,
                      2,
                    )}
                  </pre>
                </div>
              </details>
            ) : (
              <pre className="json-pre">
                {JSON.stringify(
                  selectedRunDetail.artifacts[0]?.result ?? selectedRunDetail,
                  null,
                  2,
                )}
              </pre>
            )}
          </>
        )}
      </div>
    </div>
  ) : null;

  if (mode === 'exhibition') {
    if (exView === 'attract') {
      return (
        <>
          <a className="skip-link" href="#main-content">
            본문으로 바로가기
          </a>
          <AttractScreen
            gpu={gpu}
            theme={theme}
            onToggleTheme={toggleTheme}
            onStartExhibition={() => navigateExhibition('home')}
            onQuickStartMeeting={handleQuickStartMeeting}
            onOpenExpert={() => selectLab('file-stt')}
          />
          {runDetailModal}
        </>
      );
    }

    const isInTour = exView !== 'home';

    return (
      <div className="ex-shell">
        <a className="skip-link" href="#ex-main">
          본문으로 바로가기
        </a>

        <header className="ex-topbar">
          <div className="row ex-topbar__brand" style={{ gap: 8 }}>
            <button
              type="button"
              className="ex-brand-btn"
              onClick={() => navigateExhibition('home')}
              title="4가지 체험 코스 홈으로 이동 (체험 기록 유지)"
            >
              <span className="brand__dot" aria-hidden="true" />
              <span>TeamFlow AI 체험관</span>
            </button>
            <button
              type="button"
              className={`btn btn--sm${exView === 'home' ? ' btn--primary' : ''}`}
              onClick={() => navigateExhibition('home')}
            >
              4가지 코스 홈
            </button>
          </div>

          {isInTour && (
            <nav ref={stepNavRef} className="ex-step-pills" aria-label="전시 체험 코스 바로가기">
              {EXHIBITION_COURSES.map((c) => (
                <button
                  key={c.id}
                  type="button"
                  className={`ex-step-pill${exView === c.id ? ' is-active' : ''}`}
                  aria-current={exView === c.id ? 'page' : undefined}
                  onClick={() => navigateExhibition(c.id)}
                >
                  <span className="mono">{c.num}</span>
                  <span>{c.shortLabel}</span>
                </button>
              ))}
            </nav>
          )}

          <div className="row ex-topbar__actions" style={{ gap: 6 }}>
            <button
              type="button"
              className="ex-trust-pill ex-trust-pill--btn"
              onClick={() => navigateExhibition('gpu')}
              title="로컬 그래픽카드 상태 자세히 보기"
            >
              <span className="ex-live-dot" aria-hidden="true" />
              <span>{gpuShortName}</span>
            </button>
            <button
              type="button"
              className="btn btn--sm"
              onClick={handleResetSession}
              title="앞사람 기록을 모두 비우고 처음 화면에서 새로 시작"
            >
              새 체험 (초기화)
            </button>
            <button
              type="button"
              className="btn btn--sm"
              onClick={() => selectLab('file-stt')}
              title="심사위원·개발자용 9개 개별 AI 모듈 실험실 열기"
            >
              전문가 실험실
            </button>
            <button
              type="button"
              className="btn btn--sm theme-btn-label"
              onClick={toggleTheme}
              aria-label={theme === 'dark' ? '밝은 화면으로 전환' : '어두운 화면으로 전환'}
            >
              <span aria-hidden="true">{theme === 'dark' ? '☀' : '☾'}</span>
              <span>{theme === 'dark' ? '밝게' : '어둡게'}</span>
            </button>
          </div>
        </header>

        <main id="ex-main" className="ex-main" tabIndex={-1} key={`ex-${sessionEpoch}`}>
          {offline && (
            <div className="offline-banner" role="alert">
              <span>로컬 AI 체험 서버 연결이 잠시 끊겼습니다.</span>
              <button type="button" className="btn btn--sm" onClick={() => void refreshAll()}>
                다시 연결
              </button>
            </div>
          )}

          {exView === 'home' ? (
            <ExhibitionHome
              onSelectCourse={(id) => navigateExhibition(id)}
              onOpenExpert={() => selectLab('file-stt')}
            />
          ) : (
            <Suspense
              fallback={
                <div className="card" role="status">
                  체험 화면을 준비하고 있습니다…
                </div>
              }
            >
              {exView === 'meeting' && (
                <MeetingStoryTour
                  sampleAudioFiles={sampleAudioFiles}
                  sampleAudioCatalog={sampleAudioCatalog}
                  sprintUtterances={exMeetingUtts}
                  ineffUtterances={exIneffUtts}
                  autoRunNonce={autoRunMeetingNonce}
                  onRunComplete={handleRunComplete}
                  onNextCourse={() => navigateExhibition('voice')}
                />
              )}
              {exView === 'voice' && (
                <LiveVoiceTour
                  onRunComplete={handleRunComplete}
                  onNextCourse={() => navigateExhibition('assistant')}
                />
              )}
              {exView === 'assistant' && (
                <AiAssistantTour
                  corpus={exQaCorpus}
                  sampleQuestions={exQaQuestions}
                  smartAssistPreset={exAssistPreset}
                  onRunComplete={handleRunComplete}
                  onNextCourse={() => navigateExhibition('gpu')}
                />
              )}
              {exView === 'gpu' && (
                <LocalGpuStory
                  gpu={gpu}
                  runs={runs}
                  teamflowAppUrl={config.teamflow_app_url}
                  onSelectRun={(id) => void openRunDetail(id)}
                  onOpenExpert={() => selectLab('file-stt')}
                  onFinishAndReset={handleResetSession}
                />
              )}
            </Suspense>
          )}
        </main>

        <IdleResetOverlay
          active={idleActive}
          idleTimeoutSec={config.idle_timeout_sec}
          countdownSec={config.idle_countdown_sec}
          onReset={handleResetSession}
        />
        {runDetailModal}
      </div>
    );
  }

  return (
    <div className="studio" key={`exp-${sessionEpoch}`}>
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
                <div className="brand__sub">전문가 · 심사위원 실험실</div>
              </div>
            </div>
            <div className="row" style={{ gap: 6 }}>
              <button
                type="button"
                className="btn btn--sm theme-btn-label"
                onClick={toggleTheme}
                aria-label={theme === 'dark' ? '밝은 화면으로 전환' : '어두운 화면으로 전환'}
              >
                <span aria-hidden="true">{theme === 'dark' ? '☀' : '☾'}</span>
                <span>{theme === 'dark' ? '밝게' : '어둡게'}</span>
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

          <div style={{ display: 'grid', gap: 6, marginBottom: 10 }}>
            <button
              type="button"
              className="btn btn--primary ex-return-btn"
              style={{ marginBottom: 0 }}
              onClick={() => navigateExhibition('home')}
            >
              ← 쉬운 전시 체험관으로 돌아가기
            </button>
            <button
              type="button"
              className="btn btn--sm"
              style={{ width: '100%' }}
              onClick={handleResetSession}
            >
              새 관람객 초기화 (기록 비우기)
            </button>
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
                sampleAudioCatalog={sampleAudioCatalog}
                onRunComplete={handleRunComplete}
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
              <LiveCaptionLab onRunComplete={handleRunComplete} />
            </div>
          )}

          {visited.has('translate') && (
            <div className="lab-panel" hidden={active !== 'translate'}>
              <TranslateLab
                samples={presets.translation_samples?.samples ?? []}
                onRunComplete={handleRunComplete}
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
                onRunComplete={handleRunComplete}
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
                onRunComplete={handleRunComplete}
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
                onRunComplete={handleRunComplete}
              />
            </div>
          )}

          {visited.has('qa') && (
            <div className="lab-panel" hidden={active !== 'qa'}>
              <SemanticQaLab
                corpus={presets.multi_meeting_corpus?.corpus ?? []}
                sampleQuestions={presets.multi_meeting_corpus?.sample_questions ?? []}
                onRunComplete={handleRunComplete}
              />
            </div>
          )}

          {visited.has('assist') && (
            <div className="lab-panel" hidden={active !== 'assist'}>
              <SmartAssistLab
                preset={presets.smart_assist_sample}
                onRunComplete={handleRunComplete}
              />
            </div>
          )}

          {visited.has('gpu') && (
            <div className="lab-panel" hidden={active !== 'gpu'}>
              <GpuMonitorLab
                gpu={gpu}
                runs={runs}
                canUnload={canUnloadGpu}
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
                {r.preview && (
                  <span
                    style={{
                      fontSize: 11,
                      overflow: 'hidden',
                      textOverflow: 'ellipsis',
                      whiteSpace: 'nowrap',
                    }}
                  >
                    {r.preview}
                  </span>
                )}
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

      <IdleResetOverlay
        active={idleActive}
        idleTimeoutSec={config.idle_timeout_sec}
        countdownSec={config.idle_countdown_sec}
        onReset={handleResetSession}
      />
      {runDetailModal}
    </div>
  );
}
