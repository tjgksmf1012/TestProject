import { useCallback, useEffect, useState } from 'react';
import { showcaseApi, type GpuStatus, type RunSummary } from './api.ts';
import { FileSttLab } from './labs/FileSttLab.tsx';
import { LiveCaptionLab } from './labs/LiveCaptionLab.tsx';
import { MeetingLabs, type ScriptUtterance } from './labs/MeetingLabs.tsx';
import { GpuMonitorLab, SemanticQaLab, SmartAssistLab } from './labs/QaAndAssistLabs.tsx';
import { TranslateLab } from './labs/TranslateLab.tsx';

type LabId =
  | 'live-caption'
  | 'file-stt'
  | 'translate'
  | 'meeting'
  | 'utterance'
  | 'inefficiency'
  | 'qa'
  | 'assist'
  | 'gpu';

const NAV_ITEMS: Array<{ id: LabId; label: string; code: string }> = [
  { id: 'live-caption', label: '실시간 자막·번역', code: 'AI-02' },
  { id: 'file-stt', label: '파일 전사·화자분리', code: 'AI-01' },
  { id: 'translate', label: 'AI 번역·비교', code: 'AI-03' },
  { id: 'meeting', label: '회의 종합 분석', code: 'AI-04' },
  { id: 'utterance', label: '13종 발화 분류', code: 'AI-05' },
  { id: 'inefficiency', label: '비효율 회의 탐지', code: 'AI-06' },
  { id: 'qa', label: '시맨틱 근거 Q&A', code: 'AI-07' },
  { id: 'assist', label: '브리핑·업무 초안', code: 'AI-08' },
  { id: 'gpu', label: 'GPU · 벤치마크', code: 'AI-09' },
];

export default function App() {
  const [active, setActive] = useState<LabId>('live-caption');
  const [gpu, setGpu] = useState<GpuStatus | null>(null);
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [presets, setPresets] = useState<Record<string, any>>({});
  const [sampleAudioFiles, setSampleAudioFiles] = useState<string[]>([]);
  const [transferredUtts, setTransferredUtts] = useState<ScriptUtterance[] | null>(null);

  const refreshTelemetry = useCallback(async () => {
    try {
      const [g, r] = await Promise.all([showcaseApi.gpuStatus(), showcaseApi.runs()]);
      setGpu(g);
      setRuns(r.runs);
    } catch {
      /* ignore transient poll error */
    }
  }, []);

  useEffect(() => {
    void showcaseApi
      .presets()
      .then((res) => {
        setPresets(res.presets ?? {});
        setSampleAudioFiles(res.sample_audio_files ?? []);
      })
      .catch(() => undefined);
    void refreshTelemetry();
    const timer = window.setInterval(() => void refreshTelemetry(), 4000);
    return () => window.clearInterval(timer);
  }, [refreshTelemetry]);

  const handleUnload = async (slot: string | null) => {
    await showcaseApi.gpuUnload(slot);
    await refreshTelemetry();
  };

  const vramPct =
    gpu && gpu.gpu.vram_total_mb > 0
      ? Math.min(100, Math.round((gpu.gpu.vram_used_mb / gpu.gpu.vram_total_mb) * 100))
      : 0;

  const sprintUtts: ScriptUtterance[] =
    transferredUtts ?? presets.sprint_meeting?.utterances ?? [];
  const ineffUtts: ScriptUtterance[] = presets.inefficient_meeting?.utterances ?? [];

  return (
    <div className="studio">
      <aside className="rail">
        <div>
          <div className="brand">
            <span className="brand__dot" />
            <div>
              <div className="brand__title">TeamFlow AI Studio</div>
              <div className="brand__sub">로컬 GPU 실모델 체험관</div>
            </div>
          </div>

          <nav className="rail__nav" aria-label="AI 체험 모듈">
            {NAV_ITEMS.map((item) => (
              <button
                key={item.id}
                type="button"
                className={`nav-btn${active === item.id ? ' is-active' : ''}`}
                onClick={() => setActive(item.id)}
              >
                <span>{item.label}</span>
                <span className="nav-btn__code">{item.code}</span>
              </button>
            ))}
          </nav>
        </div>

        <div className="rail__gpu">
          <div className="row" style={{ justifyContent: 'space-between', fontSize: 12 }}>
            <strong>{gpu?.gpu.available ? 'RTX 4090' : 'CPU 모드'}</strong>
            <span className="mono muted">{vramPct}%</span>
          </div>
          <div className="gpu-bar">
            <div className="gpu-bar__fill" style={{ width: `${vramPct}%` }} />
          </div>
          <div className="mono muted" style={{ fontSize: 11 }}>
            {gpu
              ? `${gpu.gpu.vram_used_mb} / ${gpu.gpu.vram_total_mb} MB`
              : '연결 확인 중…'}
          </div>
        </div>
      </aside>

      <main className="stage">
        {active === 'live-caption' && <LiveCaptionLab />}
        {active === 'file-stt' && (
          <FileSttLab
            sampleAudioFiles={sampleAudioFiles}
            onRunComplete={() => void refreshTelemetry()}
            onSendToAnalysis={(utts) => {
              setTransferredUtts(utts);
              setActive('meeting');
            }}
          />
        )}
        {active === 'translate' && (
          <TranslateLab
            samples={presets.translation_samples?.samples ?? []}
            onRunComplete={() => void refreshTelemetry()}
          />
        )}
        {(active === 'meeting' || active === 'utterance' || active === 'inefficiency') && (
          <MeetingLabs
            key={`${active}-${transferredUtts ? 'custom' : 'preset'}`}
            mode={active}
            initialUtterances={sprintUtts}
            inefficientPreset={ineffUtts}
            onRunComplete={() => void refreshTelemetry()}
          />
        )}
        {active === 'qa' && (
          <SemanticQaLab
            corpus={presets.multi_meeting_corpus?.corpus ?? []}
            sampleQuestions={presets.multi_meeting_corpus?.sample_questions ?? []}
            onRunComplete={() => void refreshTelemetry()}
          />
        )}
        {active === 'assist' && (
          <SmartAssistLab
            preset={presets.smart_assist_sample}
            onRunComplete={() => void refreshTelemetry()}
          />
        )}
        {active === 'gpu' && (
          <GpuMonitorLab gpu={gpu} runs={runs} onUnload={(slot) => void handleUnload(slot)} />
        )}
      </main>

      <aside className="telemetry">
        <h2 className="telemetry__title">GPU & 실행 계측</h2>
        <div className="stat-grid">
          <div className="stat">
            <span className="stat__k">여유 VRAM</span>
            <span className="stat__v">{gpu ? `${gpu.gpu.vram_free_mb} MB` : '-'}</span>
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
            <span className="stat__k">허브 연동</span>
            <span className="stat__v">{gpu?.via_hub ? 'Hub :8830' : '로컬 직접'}</span>
          </div>
        </div>

        <h2 className="telemetry__title" style={{ marginTop: 6 }}>
          최근 실행 ({runs.length})
        </h2>
        <div className="seg-list" style={{ maxHeight: 'none' }}>
          {runs.slice(0, 8).map((r) => (
            <div key={r.id} className="seg-row" style={{ padding: '8px 10px' }}>
              <div className="seg-row__head">
                <span className="badge badge--accent">{r.module_type}</span>
                <span className="mono" style={{ fontSize: 11 }}>
                  {r.latency_ms}ms
                </span>
              </div>
              <span className="mono muted" style={{ fontSize: 11, overflow: 'hidden', textOverflow: 'ellipsis' }}>
                {r.model_name}
              </span>
            </div>
          ))}
        </div>
      </aside>
    </div>
  );
}
